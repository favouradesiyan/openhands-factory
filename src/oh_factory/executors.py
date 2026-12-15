"""Executors that run one stage in a fresh OpenHands conversation.

``ApiExecutor`` uses the SDK ``Agent``; ``AcpExecutor`` uses ``ACPAgent``.
Both return the conversation id so state can record it.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from acp.exceptions import RequestError
from acp.schema import SessionNotification, SessionConfigOptionSelect
from litellm.exceptions import AuthenticationError
from openhands.sdk import LLM, Conversation
from openhands.sdk.agent import ACPAgent
from openhands.sdk.agent.acp_contracts import extract_session_models
from openhands.sdk.conversation.response_utils import get_agent_final_response
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.settings.acp_providers import ACP_PROVIDERS
from pydantic import SecretStr, Field, ValidationError

from .config import AcpProfile, ApiProfile
from .errors import StageBlocked
from .fallback import acp_failure, conflicts
from .api_fallback import RuntimeFallbackStrategy, selected_api_profile
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from .environment import agent_environment

ACP_IDENTITY_SOURCE = "acp_config_option_response"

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


class VerifiedACPAgent(ACPAgent):
    required_model: str | None = Field(default=None, exclude=True)
    forbidden_models: set[str] = Field(default_factory=set, exclude=True)
    turn: dict = Field(default_factory=dict, exclude=True, repr=False)
    identity_callback: object = Field(default=None, exclude=True, repr=False)
    prompt_guard: object = Field(default=None, exclude=True, repr=False)

    @property
    def turn_started(self):
        return self.turn.get("started", False)

    @property
    def verified_model_id(self):
        return self.turn.get("model")

    def _check_identity(self, actual):
        if not isinstance(actual, str) or not actual.strip():
            raise StageBlocked("ACP server did not report its selected model", "ModelIdentityMissing")
        if self.required_model and actual != self.required_model:
            raise StageBlocked(f"requested {self.required_model!r}, server reported {actual!r}", "ModelMismatch")
        if conflicts(actual, self.forbidden_models, api=True):
            raise StageBlocked("independent review requires a verified different model", "ModelConflict")

    @staticmethod
    def _reported_model(response):
        # The SDK helper selects the first model option; duplicate selectors are
        # ambiguous evidence even when the protocol schema accepts them.
        options = getattr(response, "config_options", None)
        if not isinstance(options, list):
            return None
        models = [option for option in options
                  if option.id == "model" or option.category == "model"]
        if len(models) != 1 or models[0].id != "model":
            return None
        actual = extract_session_models(response).current_model_id
        return actual if isinstance(actual, str) and actual.strip() else None

    @staticmethod
    def _raw_reported_model(message):
        # ACP's collection parser drops invalid options. Count raw selectors
        # first, then validate the sole selector without that lossy filtering.
        if not isinstance(message, dict) or "config_options" in message or "models" in message:
            return None
        options = message.get("configOptions")
        if not isinstance(options, list) or any(not isinstance(option, dict) for option in options):
            return None
        models = [option for option in options
                  if option.get("id") == "model" or option.get("category") == "model"]
        if len(models) != 1 or models[0].get("id") != "model" or "current_value" in models[0]:
            return None
        try:
            actual = SessionConfigOptionSelect.model_validate(models[0]).current_value
        except ValueError:
            return None
        return actual if isinstance(actual, str) and actual.strip() else None

    def _observe_identity_updates(self):
        # Observe raw messages before the ACP router can discard malformed updates.
        if self.turn.get("observing"):
            return
        connection = getattr(self._conn, "_conn", None)
        if not callable(getattr(connection, "add_observer", None)):
            raise StageBlocked("ACP model updates cannot be verified", "ModelIdentityMissing")

        def observe(event):
            message = event.message
            if event.direction == "outgoing":
                params = message.get("params", {})
                if (message.get("method") == "session/set_config_option"
                        and params.get("configId") == "model" and params.get("sessionId") == self._session_id):
                    self.turn["selection_rpc"] = message.get("id")
                return
            if event.direction != "incoming":
                return
            if ("result" in message and message.get("id") is not None
                    and message.get("id") == self.turn.get("selection_rpc")):
                actual = self._raw_reported_model(message["result"])
                self.turn["selection_response"] = actual
                self._record_identity(actual)
                return
            if message.get("method") != "session/update":
                return
            params = message.get("params")
            if not isinstance(params, dict):
                return
            session_id = params.get("sessionId", params.get("session_id"))
            if isinstance(session_id, str) and session_id != self._session_id:
                return
            update = params.get("update")
            if not isinstance(update, dict):
                return
            tag = update.get("sessionUpdate", update.get("session_update"))
            model_fields = {"configOptions", "config_options", "models", "model", "modelId", "model_id",
                            "currentModelId", "current_model_id"}
            if tag != "config_option_update" and not model_fields.intersection(update):
                return
            try:
                if (update.get("sessionUpdate") != "config_option_update"
                        or "session_update" in update or "config_options" in update
                        or (model_fields - {"configOptions"}).intersection(update)):
                    raise ValueError("ambiguous model update")
                actual = self._raw_reported_model(update)
                if actual != self._reported_model(SessionNotification.model_validate(params).update):
                    actual = None
            except ValueError:
                actual = None
            self._record_identity(actual)

        connection.add_observer(observe)
        self.turn["observing"] = True

    def _record_identity(self, actual):
        self.turn["model"] = actual
        if self.turn_started:
            self.turn.setdefault("models", []).append(actual)
        if self.turn.get("selection_started"):
            try:
                self._check_identity(actual)
                if actual != self.turn.get("selected_model", self.turn["selection_request"]):
                    raise StageBlocked("ACP server changed model during the turn", "ModelMismatch")
            except StageBlocked as exc:
                self.turn.setdefault("identity_error", exc)

    async def _do_acp_prompt(self, prompt_blocks):
        # This hook runs for every SDK retry, before any prompt reaches the server.
        if self.prompt_guard:
            self.prompt_guard()
        if self.turn.get("identity_error"):
            raise self.turn["identity_error"]
        self._check_identity(self.verified_model_id)
        self.turn["started"] = True
        self.turn.setdefault("models", []).append(self.verified_model_id)
        return await super()._do_acp_prompt(prompt_blocks)

    def step(self, conversation, on_event, on_token=None):
        # A successful SDK model switch can echo the requested alias. Only the
        # protocol response's currentValue is evidence of the server's selection.
        requested = self.required_model or self.current_model_id
        if not requested or not self._model_via_config_option or not self.has_live_acp_session:
            raise StageBlocked("ACP server cannot verify its selected model", "ModelIdentityMissing")
        self._observe_identity_updates()
        self.turn["selection_request"] = requested
        self.turn["selection_started"] = True
        self.turn.pop("selection_response", None)
        try:
            response = self._executor.run_async(
                self._conn.set_config_option(config_id="model", value=requested, session_id=self._session_id),
                timeout=self.acp_prompt_timeout,
            )
        except Exception as exc:
            if self.turn.get("identity_error"):
                raise self.turn["identity_error"] from exc
            if isinstance(exc, ValidationError) or (isinstance(exc, RequestError) and exc.code in (-32601, -32602)):
                raise StageBlocked("ACP server cannot report its selected model", "ModelIdentityMissing") from exc
            raise
        actual = self._reported_model(response)
        if actual != self.turn.get("selection_response"):
            actual = None
        self.turn["model"] = actual if isinstance(actual, str) and actual.strip() else None
        self._check_identity(actual)
        if self.turn.get("identity_error"):
            raise self.turn["identity_error"]
        self.turn["selected_model"] = actual
        try:
            result = super().step(conversation, on_event, on_token)
        except Exception as exc:
            if self.turn.get("identity_error"):
                raise self.turn["identity_error"] from exc
            raise
        finally:
            # Notifications arrive on the SDK's async thread; checkpoint their
            # evidence back on the coordinator thread, including failed turns.
            if self.identity_callback and self.turn_started:
                primary_error = sys.exception()
                try:
                    self.identity_callback({"model": self.verified_model_id,
                                            "models": list(dict.fromkeys(self.turn["models"])),
                                            "model_identity_source": ACP_IDENTITY_SOURCE})
                except Exception as exc:
                    if primary_error is None or getattr(exc, "code", None) == "LeaseLost":
                        raise
                    primary_error.add_note(f"Final identity checkpoint also failed: {type(exc).__name__}")
        if self.turn.get("identity_error"):
            raise self.turn["identity_error"]
        return result


def _persist(d: Path | None) -> str | None:
    return str(d) if d else None


@dataclass
class RemoteDispatch:
    started: bool = False


def _classify(exc: BaseException, label: str, *, in_turn=False, remote=False) -> Exception:
    """Turn auth/launch/timeout failures into actionable StageBlocked errors.

    ``Conversation.run()`` wraps in-turn failures in ``ConversationRunError``, so
    unwrap to the original exception before classifying.
    """
    if isinstance(exc, ConversationRunError):
        if isinstance(exc.original_exception, Exception):
            original = _classify(exc.original_exception, label, in_turn=in_turn, remote=remote)
            if not remote or isinstance(original, StageBlocked) or exc.conversation_error is None:
                return original
        # The remote event contains rendered detail, never a typed provider failure.
        if remote or label.startswith("acp:"):
            return StageBlocked(f"{label}: conversation failed", "ConversationRunError")
        err = exc.conversation_error
        return StageBlocked(f"{label}: {err.detail if err else exc}",
                            err.code if err else "ConversationRunError")
    if remote and isinstance(exc, (ConnectionError, EOFError, OSError)):
        return StageBlocked("isolated conversation unavailable", "IsolationUnavailable")
    failure = acp_failure(exc, label, in_turn=in_turn) if label.startswith("acp:") else None
    if failure:
        return failure
    if isinstance(exc, RequestError) and exc.code == -32000:
        return StageBlocked(
            f"{label}: the provider reports it is not signed in. Sign in on "
            f"this host (e.g. `codex login`, or export the approved API key) and retry.",
            "ACPAuthRequired",
        )
    if isinstance(exc, RequestError):
        return StageBlocked(f"{label}: unclassified provider failure", "Blocked")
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


def _drive_turn(conversation, prompt: str, on_conversation, label: str, persist: str | None,
                before_run=None, remote=None) -> StageResult:
    """Send one message, run to completion, and map any non-success to StageBlocked."""
    cid = str(conversation.id)
    on_conversation(cid)
    try:
        conversation.send_message(prompt)
        if before_run:
            before_run()
        if remote is not None:
            remote.started = True
        conversation.run()
    except Exception as exc:
        started = remote.started if remote is not None else getattr(conversation.agent, "turn_started", False)
        raise _classify(exc, label, in_turn=started, remote=remote is not None) from exc
    events = list(conversation.state.events)
    errors = [e for e in events if isinstance(e, ConversationErrorEvent)]
    if errors:
        if remote is not None or label.startswith("acp:"):
            raise StageBlocked(f"{label}: conversation failed", "ConversationRunError")
        raise StageBlocked(f"{label}: {errors[-1].detail}", errors[-1].code)
    output = get_agent_final_response(events)
    status = conversation.state.execution_status
    if status != ConversationExecutionStatus.FINISHED:
        # Idle timeouts and stuck loops end run() without raising.
        raise StageBlocked(
            f"{label}: run ended as {status.value!r}, not finished.",
            "ACPTimeout" if label.startswith("acp:") and status == ConversationExecutionStatus.ERROR
                and output.startswith("ACP prompt timed out") else f"Run{status.value.title()}",
        )
    return StageResult(
        conversation_id=cid,
        output=output,
        evidence={"executor": label, "events": len(events), "persistence_dir": persist},
    )


def _metadata(conversation, models=None, contributed=True, rejected=False, remote=None):
    stats = getattr(conversation, "conversation_stats", None)
    metrics = stats.get_combined_metrics() if stats is not None else None
    usage = metrics.accumulated_token_usage if metrics is not None and metrics.token_usages else None
    accounting = {
        "tokens": usage.model_dump(include={"prompt_tokens", "completion_tokens",
            "cache_read_tokens", "cache_write_tokens", "reasoning_tokens"}) if usage else None,
        "cost": metrics.accumulated_cost if metrics is not None and metrics.costs else None,
    }
    if remote is not None:
        return {"model": None, "models": [None] if remote.started else [],
                "contributed": remote.started, **accounting}
    agent = getattr(conversation, "agent", None)
    model = (agent.verified_model_id if isinstance(agent, VerifiedACPAgent)
             else getattr(agent, "current_model_id", None))
    contributed = getattr(agent, "turn_started", contributed)
    api_models = models is not None
    if api_models:
        # Every successful SDK call records a response latency, including auxiliary calls.
        if metrics is not None and len(metrics.response_latencies) > len(models):
            models = [*models, None]
        # A credential rejection before any response proves the provider never started a turn.
        contributed = contributed and not (rejected and not models)
        model = models[-1] if models else None
        if not models and contributed:
            models = [None]
    else:
        models = (agent.turn.get("models", [model]) if isinstance(agent, VerifiedACPAgent)
                  else [model]) if contributed else []
    return {"model": model, "models": list(dict.fromkeys(models)), "contributed": contributed,
            **({"model_identity_source": ACP_IDENTITY_SOURCE}
               if isinstance(agent, VerifiedACPAgent) and contributed else {}),
            **accounting}


def _drive(conversation, prompt, on_conversation, label, persist, *, models=None,
           requested=None, remote=None):
    contributed = False

    def before_run():
        nonlocal contributed
        if remote is None and label.startswith("acp:") and not isinstance(conversation.agent, VerifiedACPAgent):
            actual = getattr(conversation.agent, "current_model_id", None)
            if requested and actual != requested:
                raise StageBlocked(f"{label}: requested {requested!r}, effective {actual!r}", "ModelMismatch")
            raise StageBlocked("ACP adapter identity evidence unavailable", "ModelIdentityMissing")
        contributed = True

    try:
        result = _drive_turn(conversation, prompt, on_conversation, label, persist, before_run, remote)
    except BaseException as exc:
        # Fetching remote stats can fail again and mask the original typed error.
        exc.stage_metadata = _metadata(conversation if remote is None else None, models, contributed,
                                       rejected=getattr(exc, "code", None) == "ApiAuthRequired", remote=remote)
        raise
    result.metadata = _metadata(conversation, models, contributed, remote=remote)
    if label.startswith("acp:") and requested and result.metadata["model"] != requested:
        error = StageBlocked("effective ACP model changed during the stage", "ModelMismatch")
        error.stage_metadata = result.metadata
        raise error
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
        self.independent_models = set()
        self.agent_context = None
        self.response_models = []
        self.fallback_profiles = {}
        self.effective_profile = name
        self.fallback_reason = None
        self.profile_store_dir = None
        self.identity_error = False
        self.api_fallbacks = []
        self.conversation = self.outcome = None

    def record_response(self, filename, data, usage_id=None, configured_model=None):
        try:
            payload = json.loads(data)
            if "error" in payload and "response" not in payload:
                return
            actual = payload.get("response", {}).get("model")
            actual = actual if isinstance(actual, str) and actual.strip() else None
            selected = selected_api_profile.get()
            requested = selected[1] if selected else payload.get("kwargs", {}).get("model") or configured_model
            self.response_models.append(actual)
            self.effective_profile = selected[0] if selected else self.name
            if self.independent_models and (conflicts(actual, self.independent_models, api=True)
                    or not requested or actual not in (requested, requested.split("/", 1)[-1])):
                self.identity_error = True
        except Exception:
            self.response_models.append(None)
            self.identity_error = True

    def record_fallback(self, name, error):
        self.fallback_reason = (f"{error.code}: {error}" if isinstance(error, StageBlocked)
                                else f"{type(error).__name__}: SDK per-call fallback")
        self.api_fallbacks.append({"profile": name, "reason": self.fallback_reason})

    def build_agent(self, model: str | None):
        from openhands.tools.preset.default import get_default_agent

        key = self.env.get(self.profile.api_key_env) if self.profile.api_key_env else None
        llm = LLM(
            log_completions_to_file=True,
            model=model or self.profile.model,
            base_url=self.profile.base_url,
            api_key=SecretStr(key) if key else None,
            usage_id=f"oh-factory-{self.name}",
        )
        if self.fallback_profiles:
            store = LLMProfileStore(self.profile_store_dir)
            runtime = {}
            names = []
            for index, (name, profile) in enumerate(self.fallback_profiles.items()):
                if conflicts(profile.model, self.independent_models, api=True):
                    continue
                key = (profile.model, profile.base_url)
                if key in runtime:
                    raise StageBlocked("API fallback profiles must have distinct model/endpoint pairs", "FallbackConflict")
                runtime[key] = (name, profile, self.env, self.record_fallback)
                disk_name = f"candidate-{index}"
                store.save(disk_name, LLM(model=profile.model, base_url=profile.base_url, api_key=None,
                                          log_completions_to_file=True))
                names.append(disk_name)
            llm.fallback_strategy = RuntimeFallbackStrategy(fallback_llms=names,
                profile_store_dir=store.base_dir, runtime=runtime)
        llm.telemetry.set_log_completions_callback(
            lambda filename, data: self.record_response(filename, data, configured_model=llm.telemetry.model_name))
        agent = get_default_agent(llm=llm, cli_mode=True)
        if self.agent_context is not None:
            agent = agent.model_copy(update={"agent_context": self.agent_context})
        for agent_llm in agent.get_all_llms():
            agent_llm.telemetry.set_log_completions_callback(
                lambda filename, data, telemetry=agent_llm.telemetry:
                    self.record_response(filename, data, configured_model=telemetry.model_name))
        from openhands.tools.terminal import TerminalTool
        for tool in agent.tools:
            if tool.name == TerminalTool.name:
                # A shared tmux server can retain an older, credential-bearing environment.
                tool.params = {**tool.params, "terminal_type": "subprocess"}
        return agent

    def run_stage(self, prompt, workspace, model, on_conversation,
                  persistence_dir=None) -> StageResult:
        self.conversation = self.outcome = None
        self.response_models, self.api_fallbacks = [], []
        self.effective_profile, self.fallback_reason = self.name, None
        try:
            with TemporaryDirectory(prefix="oh-factory-api-") as directory, agent_environment(self.env):
                self.profile_store_dir = directory
                return self._run_stage(prompt, workspace, model, on_conversation, persistence_dir)
        except BaseException as exc:
            if not hasattr(exc, "stage_metadata"):
                # Setup, cleanup or exit failures keep the attempt's established evidence; before
                # a conversation exists no provider turn can have happened.
                exc.stage_metadata = self.outcome or {
                    **_metadata(self.conversation, self.response_models, contributed=self.conversation is not None),
                    "profile": self.effective_profile, "fallback_reason": self.fallback_reason,
                    "fallbacks": self.api_fallbacks}
            raise

    def _run_stage(self, prompt, workspace, model, on_conversation,
                   persistence_dir=None) -> StageResult:
        self.response_models = []
        self.identity_error = False
        self.api_fallbacks = []
        self.effective_profile = self.name
        self.fallback_reason = None
        agent = self.build_agent(model)
        factory = self._factory or Conversation
        conversation = self.conversation = factory(agent=agent, workspace=str(workspace),
                                                   persistence_dir=_persist(persistence_dir))
        if hasattr(conversation, "llm_registry"):
            conversation.llm_registry.set_log_completions_callback(self.record_response)
        try:
            result = _drive(conversation, prompt, on_conversation, f"api:{self.name}",
                            _persist(persistence_dir), models=self.response_models)
            result.metadata.update(profile=self.effective_profile, fallback_reason=self.fallback_reason,
                                   fallbacks=self.api_fallbacks)
            self.outcome = result.metadata
            if self.identity_error and self.independent_models:
                error = StageBlocked("API responses lack verified independent model identity", "ModelMismatch")
                error.stage_metadata = result.metadata
                raise error
            return result
        except BaseException as exc:
            metadata = getattr(exc, "stage_metadata", {})
            metadata.update(profile=self.effective_profile, fallback_reason=self.fallback_reason,
                            fallbacks=self.api_fallbacks)
            if self.identity_error and self.independent_models:
                # The failed identity check stays with the retained review work, whatever a retry reports.
                metadata["models"] = list(dict.fromkeys([*metadata.get("models", []), None]))
            exc.stage_metadata = self.outcome = metadata
            raise
        finally:
            conversation.close()


class AcpExecutor:
    def __init__(self, name: str, profile: AcpProfile, env: Mapping[str, str] | None = None):
        self.name, self.profile = name, profile
        self.env = os.environ if env is None else env
        self.independent_models = set()
        self.agent_context = None
        self.on_metadata = self.before_prompt = None
        self.conversation = self.outcome = None

    def build_agent(self, model: str | None, *, remote=False) -> ACPAgent:
        p = self.profile
        options = dict(
            acp_command=p.argv,
            acp_server=p.provider,
            acp_model=model or p.model,
            acp_startup_timeout=p.startup_timeout,
            acp_prompt_timeout=p.prompt_timeout,
            agent_context=self.agent_context,
        )
        if remote:
            return ACPAgent(**options)
        return VerifiedACPAgent(
            required_model=model or p.model, forbidden_models=self.independent_models,
            identity_callback=self.on_metadata, prompt_guard=self.before_prompt, **options)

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
        self.conversation = self.outcome = None
        try:
            with agent_environment(self.env):
                return self._run_stage(prompt, workspace, model, on_conversation, persistence_dir)
        except BaseException as exc:
            if not hasattr(exc, "stage_metadata"):
                exc.stage_metadata = self.outcome or _metadata(self.conversation,
                                                               contributed=self.conversation is not None)
            raise

    def _run_stage(self, prompt, workspace, model, on_conversation,
                   persistence_dir=None) -> StageResult:
        agent = self.build_agent(model)
        conversation = None
        try:
            conversation = self.conversation = Conversation(
                agent=agent, workspace=str(workspace), secrets=self.secrets() or None,
                persistence_dir=_persist(persistence_dir),
            )
            result = _drive(conversation, prompt, on_conversation, f"acp:{self.name}",
                            _persist(persistence_dir), requested=model or self.profile.model)
            result.evidence["model_identity_source"] = "acp_config_option_response"
            self.outcome = result.metadata
            return result
        except Exception as exc:
            classified = _classify(exc, f"acp:{self.name}")
            if hasattr(exc, "stage_metadata") and not hasattr(classified, "stage_metadata"):
                classified.stage_metadata = exc.stage_metadata
            self.outcome = getattr(classified, "stage_metadata", self.outcome)
            raise classified from exc
        finally:
            # Closing the conversation also unregisters its atexit hook.
            try:
                if conversation is not None:
                    conversation.close()
            finally:
                agent.close()
