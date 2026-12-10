"""Executors that run one stage in a fresh OpenHands conversation.

``ApiExecutor`` uses the SDK ``Agent``; ``AcpExecutor`` uses ``ACPAgent``.
Both return the conversation id so state can record it.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from acp.exceptions import RequestError
from litellm.exceptions import AuthenticationError
from openhands.sdk import LLM, Conversation
from openhands.sdk.agent import ACPAgent
from openhands.sdk.conversation.response_utils import get_agent_final_response
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.settings.acp_providers import ACP_PROVIDERS
from pydantic import SecretStr

from .config import AcpProfile, ApiProfile
from .errors import StageBlocked
from .environment import agent_environment


@dataclass
class StageResult:
    conversation_id: str
    output: str
    evidence: dict
    metadata: dict = field(default_factory=dict)


class Executor(Protocol):
    def run_stage(
        self,
        prompt: str,
        workspace: Path,
        model: str | None,
        on_conversation: Callable[[str], None],
        persistence_dir: Path | None = None,
    ) -> StageResult: ...


def _persist(d: Path | None) -> str | None:
    return str(d) if d else None


def _classify(exc: BaseException, label: str) -> Exception:
    """Turn auth/launch/timeout failures into actionable StageBlocked errors.

    ``Conversation.run()`` wraps in-turn failures in ``ConversationRunError``, so
    unwrap to the original exception before classifying.
    """
    if isinstance(exc, ConversationRunError):
        if isinstance(exc.original_exception, Exception):
            return _classify(exc.original_exception, label)
        err = exc.conversation_error
        return StageBlocked(f"{label}: {err.detail if err else exc}",
                            err.code if err else "ConversationRunError")
    if isinstance(exc, RequestError) and exc.code == -32000:
        return StageBlocked(
            f"{label}: the provider reports it is not signed in ({exc}). Sign in on "
            f"this host (e.g. `codex login`, or export the approved API key) and retry.",
            "ACPAuthRequired",
        )
    if isinstance(exc, AuthenticationError) or "authentication" in type(exc).__name__.lower():
        return StageBlocked(
            f"{label}: the LLM endpoint rejected the credentials ({exc}). Check the "
            f"profile's api_key_env value and retry.",
            "ApiAuthRequired",
        )
    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return StageBlocked(
            f"{label}: cannot launch the ACP command ({exc}). Check `command` in "
            f"the profile or install the provider CLI / Node.js.",
            "ACPSpawnError",
        )
    if isinstance(exc, TimeoutError):
        return StageBlocked(f"{label}: ACP server start-up timed out ({exc}).",
                            "ACPStartupTimeout")
    return exc if isinstance(exc, Exception) else RuntimeError(str(exc))


def _drive_turn(conversation, prompt: str, on_conversation, label: str, persist: str | None) -> StageResult:
    """Send one message, run to completion, and map any non-success to StageBlocked."""
    cid = str(conversation.id)
    on_conversation(cid)
    try:
        conversation.send_message(prompt)
        conversation.run()
    except Exception as exc:
        raise _classify(exc, label) from exc
    events = list(conversation.state.events)
    errors = [e for e in events if isinstance(e, ConversationErrorEvent)]
    if errors:
        raise StageBlocked(f"{label}: {errors[-1].detail}", errors[-1].code)
    output = get_agent_final_response(events)
    status = conversation.state.execution_status
    if status != ConversationExecutionStatus.FINISHED:
        # Idle timeouts and stuck loops end run() without raising.
        raise StageBlocked(
            f"{label}: run ended as {status.value!r}, not finished. Last output: "
            f"{output[:500]!r}",
            f"Run{status.value.title()}",
        )
    return StageResult(
        conversation_id=cid,
        output=output,
        evidence={"executor": label, "events": len(events), "persistence_dir": persist},
    )


def _metadata(conversation):
    agent = getattr(conversation, "agent", None)
    model = getattr(agent, "current_model_id", None)
    if model is None and not isinstance(agent, ACPAgent):
        model = getattr(getattr(agent, "llm", None), "model", None)
    stats = getattr(conversation, "conversation_stats", None)
    metrics = stats.get_combined_metrics() if stats is not None else None
    usage = metrics.accumulated_token_usage if metrics is not None and metrics.token_usages else None
    return {
        "model": model,
        "tokens": usage.model_dump(include={"prompt_tokens", "completion_tokens",
                   "cache_read_tokens", "cache_write_tokens", "reasoning_tokens"}) if usage else None,
        "cost": metrics.accumulated_cost if metrics is not None and metrics.costs else None,
    }


def _drive(conversation, prompt, on_conversation, label, persist):
    try:
        result = _drive_turn(conversation, prompt, on_conversation, label, persist)
    except BaseException as exc:
        # Snapshot before executor finally blocks close the SDK conversation.
        exc.stage_metadata = _metadata(conversation)
        raise
    result.metadata = _metadata(conversation)
    return result


class ApiExecutor:
    def __init__(
        self,
        name: str,
        profile: ApiProfile,
        conversation_factory: Callable[..., object] | None = None,
        env: Mapping[str, str] | None = None,
    ):
        self.name, self.profile = name, profile
        self.env = os.environ if env is None else env
        self._factory = conversation_factory

    def build_agent(self, model: str | None):
        from openhands.tools.preset.default import get_default_agent

        key = self.env.get(self.profile.api_key_env) if self.profile.api_key_env else None
        llm = LLM(
            model=model or self.profile.model,
            base_url=self.profile.base_url,
            api_key=SecretStr(key) if key else None,
            usage_id=f"oh-factory-{self.name}",
        )
        agent = get_default_agent(llm=llm, cli_mode=True)
        from openhands.tools.terminal import TerminalTool
        for tool in agent.tools:
            if tool.name == TerminalTool.name:
                # A shared tmux server can retain an older, credential-bearing environment.
                tool.params = {**tool.params, "terminal_type": "subprocess"}
        return agent

    def run_stage(self, prompt, workspace, model, on_conversation,
                  persistence_dir=None) -> StageResult:
        with agent_environment(self.env):
            return self._run_stage(prompt, workspace, model, on_conversation, persistence_dir)

    def _run_stage(self, prompt, workspace, model, on_conversation,
                   persistence_dir=None) -> StageResult:
        agent = self.build_agent(model)
        factory = self._factory or Conversation
        conversation = factory(agent=agent, workspace=str(workspace),
                               persistence_dir=_persist(persistence_dir))
        try:
            return _drive(conversation, prompt, on_conversation, f"api:{self.name}",
                          _persist(persistence_dir))
        finally:
            conversation.close()


class AcpExecutor:
    def __init__(self, name: str, profile: AcpProfile, env: Mapping[str, str] | None = None):
        self.name, self.profile = name, profile
        self.env = os.environ if env is None else env

    def build_agent(self, model: str | None) -> ACPAgent:
        p = self.profile
        return ACPAgent(
            acp_command=p.argv,
            acp_server=p.provider,
            acp_model=model or p.model,
            acp_startup_timeout=p.startup_timeout,
            acp_prompt_timeout=p.prompt_timeout,
        )

    def secrets(self) -> dict[str, str]:
        """Per-conversation credentials; these override ambient environment."""
        p = self.profile
        out: dict[str, str] = {}
        var = p.effective_api_key_env
        if p.auth == "api_key" and var and self.env.get(var):
            # The key may live under an org-specific name; the provider reads its own.
            target = ACP_PROVIDERS[p.provider].api_key_env_var
            out[target] = self.env[var]
        data_dir = ACP_PROVIDERS[p.provider].data_dir_env_var
        if p.auth == "native" and data_dir in ("CODEX_HOME", "CLAUDE_CONFIG_DIR") \
                and self.env.get(data_dir):
            out[data_dir] = self.env[data_dir]
        base_var = ACP_PROVIDERS[p.provider].base_url_env_var
        if p.base_url and base_var:
            out[base_var] = p.base_url
        return out

    def run_stage(self, prompt, workspace, model, on_conversation,
                  persistence_dir=None) -> StageResult:
        with agent_environment(self.env):
            return self._run_stage(prompt, workspace, model, on_conversation, persistence_dir)

    def _run_stage(self, prompt, workspace, model, on_conversation,
                   persistence_dir=None) -> StageResult:
        agent = self.build_agent(model)
        conversation = None
        try:
            conversation = Conversation(
                agent=agent, workspace=str(workspace), secrets=self.secrets() or None,
                persistence_dir=_persist(persistence_dir),
            )
            return _drive(conversation, prompt, on_conversation, f"acp:{self.name}",
                          _persist(persistence_dir))
        finally:
            # Closing the conversation also unregisters its atexit hook.
            if conversation is not None:
                conversation.close()
            agent.close()
