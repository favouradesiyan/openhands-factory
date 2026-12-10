"""Executor profiles, per-project role assignments, and validation.

Config is trusted local TOML. It holds launch commands as argv lists and the
*names* of environment variables that carry credentials, never the values.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Annotated, Literal

from openhands.sdk.settings.acp_providers import ACP_PROVIDERS
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .errors import ConfigError


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ApiProfile(_Model):
    """OpenHands ``Agent`` backed by an LLM endpoint (including internal ones)."""

    kind: Literal["api"]
    model: str
    base_url: str | None = None
    api_key_env: str | None = None


class AcpProfile(_Model):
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


class Project(_Model):
    workspace: str = "."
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
        return data


class FactoryConfig(_Model):
    state_db: str = ".oh-factory/state.db"
    profiles: dict[str, Profile]
    projects: dict[str, Project]

    @model_validator(mode="after")
    def _cross_check(self) -> FactoryConfig:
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
        return self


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
