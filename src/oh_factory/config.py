"""Executor profiles, per-project role assignments, and validation.

Config is trusted local TOML. It holds launch commands as argv lists and the
*names* of environment variables that carry credentials, never the values.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit, urlunsplit

from openhands.sdk.settings.acp_providers import ACP_PROVIDERS
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, model_validator

from .errors import ConfigError


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FallbackPolicy(_Model):
    fallback: list[str] = Field(default_factory=list)


class ApiProfile(FallbackPolicy):
    """OpenHands ``Agent`` backed by an LLM endpoint (including internal ones)."""

    kind: Literal["api"]
    model: str
    base_url: str | None = None
    api_key_env: str | None = None


class AcpProfile(FallbackPolicy):
    """OpenHands ``ACPAgent`` driving a provider CLI over ACP."""

    kind: Literal["acp"]
    provider: str
    # "native" uses the provider's own login on this host (e.g. Codex ChatGPT
    # sign-in). "api_key" reads the provider key from ``api_key_env``.
    auth: Literal["native", "api_key"] = "native"
    api_key_env: str | None = None
    base_url: str | None = None
    # Trusted launch argv. Defaults to the pinned command from the SDK preset.
    command: list[str] | None = None
    model: str | None = None
    num_retries: int = Field(default=2, ge=0, le=10)
    retry_backoff: float = Field(default=1, ge=0, le=60)
    cooldown: float = Field(default=900, gt=0)
    partial_work: Literal["preserve", "reset"] = "preserve"
    startup_timeout: float = 120.0
    prompt_timeout: float = 1800.0

    @model_validator(mode="after")
    def _check(self) -> AcpProfile:
        if self.provider not in ACP_PROVIDERS:
            raise ValueError(
                f"unknown ACP provider {self.provider!r}; "
                f"SDK presets: {', '.join(sorted(ACP_PROVIDERS))}"
            )
        if self.command is not None and not self.command:
            raise ValueError("command must be a non-empty argv list")
        if self.auth == "api_key" and ACP_PROVIDERS[self.provider].api_key_env_var is None:
            raise ValueError(
                f"{self.provider} has no API key variable, so auth = \"api_key\" is unsupported"
            )
        return self

    @property
    def effective_api_key_env(self) -> str | None:
        return self.api_key_env or ACP_PROVIDERS[self.provider].api_key_env_var

    @property
    def argv(self) -> list[str]:
        return list(self.command or ACP_PROVIDERS[self.provider].default_command)


Profile = Annotated[ApiProfile | AcpProfile, Field(discriminator="kind")]


class RoleAssignment(_Model):
    profile: str
    fallback: list[str] | None = None
    # Provider-supported model override for this role.
    model: str | None = None


class Stage(_Model):
    name: str
    role: str
    prompt: str


DEFAULT_STAGES = [
    Stage(
        name="implement",
        role="implement",
        prompt="Implement the following task in the workspace.\n\nTask: {task}",
    ),
    Stage(
        name="review",
        role="review",
        prompt=(
            "Review the work below for the task and report concrete problems.\n\n"
            "Task: {task}\n\nPrevious stage ({previous_stage}) output:\n{previous_output}"
        ),
    ),
]


DELIVERY_STAGES = [
    Stage(name=role, role=role, prompt="{task}")
    for role in ("planner", "plan_reviewer", "implementer", "diff_reviewer")
]


def validate_gitlab_api_url(value: str) -> str:
    message = "gitlab_api_url must be a credential-free HTTPS /api/v4 root"
    try:
        url = urlsplit(value)
        valid = (url.scheme == "https" and bool(url.hostname) and url.username is None
                 and url.password is None and not url.query and not url.fragment
                 and url.path.rstrip("/").endswith("/api/v4")
                 and all(part not in (".", "..") for part in url.path.split("/"))
                 and not any(c.isspace() or ord(c) < 32 for c in value)
                 and (url.port is None or url.port > 0))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(message)
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    if url.port and url.port != 443:
        host += f":{url.port}"
    return urlunsplit(("https", host, url.path.rstrip("/"), "", ""))

class FeaturePolicy(_Model):
    tracker_writes: bool = False
    approval: Literal["parent-label", "approved-spec"] = "parent-label"
    approval_label: str = Field(default="factory:approved", min_length=1)
    max_active: int = Field(default=2, ge=1)


class FeedbackPolicy(_Model):
    max_repairs: int = Field(default=2, ge=0)
    # Provider user names paired with immutable user IDs; no name-only trust.
    review_bots: dict[str, StrictInt] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _identities(self):
        if any(not name.strip() or type(uid) is not int or uid < 1
               for name, uid in self.review_bots.items()):
            raise ValueError("review_bots requires nonempty names and positive user IDs")
        return self


class Project(_Model):
    workspace: str = "."
    scm: Literal["github", "gitlab"] | None = None
    gitlab_api_url: str = "https://gitlab.com/api/v4"
    repo: str | None = None
    token_env: str | None = None
    base_branch: str = "main"
    ready_label: str = "factory:ready"
    publication: Literal["dry-run", "enabled"] = "dry-run"
    branch_prefix: str = "factory/"
    checks: list[str] = Field(default_factory=list)
    check_timeout: float = Field(default=600, gt=0)
    lease_seconds: float = Field(default=120, ge=1)
    max_active: int = Field(default=2, ge=1)
    feature: FeaturePolicy = Field(default_factory=FeaturePolicy)
    feedback: FeedbackPolicy = Field(default_factory=FeedbackPolicy)

    roles: dict[str, RoleAssignment]
    stages: list[Stage] = Field(default_factory=lambda: list(DEFAULT_STAGES))

    @model_validator(mode="before")
    @classmethod
    def _short_roles(cls, data):
        if isinstance(data, dict) and isinstance(data.get("roles"), dict):
            data = {**data, "roles": {
                k: {"profile": v} if isinstance(v, str) else v
                for k, v in data["roles"].items()
            }}
        if isinstance(data, dict) and data.get("scm") and "stages" not in data:
            data = {**data, "stages": list(DELIVERY_STAGES)}
        return data

    @model_validator(mode="after")
    def _delivery(self):
        if self.scm:
            if self.scm == "github":
                if not self.repo or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo):
                    raise ValueError("delivery requires an owner/repository repo")
            else:
                if not self.repo or not (re.fullmatch(r"[1-9][0-9]*", self.repo) or (
                    re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", self.repo)
                    and all(part not in (".", "..") for part in self.repo.split("/"))
                )):
                    raise ValueError("GitLab repo must be a numeric project ID or group/subgroup/project path")
                self.gitlab_api_url = validate_gitlab_api_url(self.gitlab_api_url)
            if (not self.token_env or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.token_env)
                    or not self.ready_label or not self.checks or any(not c.strip() for c in self.checks)):
                raise ValueError("delivery requires token_env, ready_label and checks")
            if (not re.fullmatch(r"[A-Za-z0-9_-]+/", self.branch_prefix)
                    or "codex" in self.branch_prefix.lower()):
                raise ValueError("branch_prefix must be a bot-owned prefix ending in / (no codex)")
            if not self.base_branch or self.base_branch.startswith("-"):
                raise ValueError("invalid base_branch")
            if [s.name for s in self.stages] != [s.name for s in DELIVERY_STAGES] or any(
                s.role != s.name for s in self.stages
            ):
                raise ValueError("delivery stages must be planner, plan_reviewer, implementer, diff_reviewer")
        return self


class FactoryConfig(_Model):
    state_db: str = ".oh-factory/state.db"
    max_active: int = Field(default=4, ge=1)
    profiles: dict[str, Profile]
    projects: dict[str, Project]

    @model_validator(mode="after")
    def _cross_check(self) -> FactoryConfig:
        for name in self.profiles:
            self.profile_chain(name)
        for pname, project in self.projects.items():
            names = [s.name for s in project.stages]
            if len(set(names)) != len(names):
                raise ValueError(f"project {pname!r}: duplicate stage names")
            for stage in project.stages:
                if stage.role not in project.roles:
                    raise ValueError(
                        f"project {pname!r}: stage {stage.name!r} uses role "
                        f"{stage.role!r} with no assignment"
                    )
            for role, assignment in project.roles.items():
                if assignment.profile not in self.profiles:
                    raise ValueError(
                        f"project {pname!r}: role {role!r} uses unknown "
                        f"profile {assignment.profile!r}"
                    )
                self.profile_chain(assignment.profile, assignment.fallback)
        publisher_vars = {p.token_env for p in self.projects.values() if p.scm}
        publisher_vars |= {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GITLAB_TOKEN", "GL_TOKEN"}
        for profile in self.profiles.values():
            key = profile.api_key_env
            if isinstance(profile, AcpProfile) and profile.auth == "api_key":
                key = profile.effective_api_key_env
            if key and key in publisher_vars:
                raise ValueError("publisher token variables cannot be used as agent API keys")
        return self

    def profile_chain(self, primary: str, override: list[str] | None = None) -> list[str]:
        """Depth-first ordered chain; validate edges even for unused profiles."""
        chain = []

        def visit(name, path):
            if name not in self.profiles:
                raise ValueError(f"unknown fallback profile {name!r}")
            if name in path:
                raise ValueError(f"fallback cycle/self-reference: {' -> '.join([*path, name])}")
            if self.profiles[name].kind != self.profiles[primary].kind:
                raise ValueError("fallback chains must use the same profile kind (ACP or API)")
            if name not in chain:
                chain.append(name)
            children = override if not path and override is not None else self.profiles[name].fallback
            if len(children) != len(set(children)):
                raise ValueError(f"duplicate fallback entries for {name!r}")
            for child in children:
                visit(child, [*path, name])

        visit(primary, [])
        return chain


def load_config(path: str | Path) -> FactoryConfig:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    try:
        return FactoryConfig.model_validate(raw)
    except ValidationError as exc:
        lines = [
            f"  {'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
        ]
        raise ConfigError(f"{path}: invalid configuration\n" + "\n".join(lines)) from exc
