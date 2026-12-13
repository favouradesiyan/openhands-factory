"""SDK Docker workspaces for read-only discovery; never fall back to host execution."""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import multiprocessing
import shlex
import signal
import time
import uuid
from threading import Condition
from contextlib import contextmanager
from pathlib import Path

from .config import AcpProfile
from .errors import StageBlocked
from .environment import agent_environment
from .executors import ApiExecutor, AcpExecutor, RemoteDispatch, StageResult, _classify, _drive
from .fallback import FALLBACK_CODES, PROVIDER_REASONS, ProviderFailure, timing


SCRATCH = "/workspace/scratch"


def _literal_key(value):
    kind = type(value)
    if kind in (list, tuple):
        content = [_literal_key(item) for item in value]
    elif kind is dict:
        content = [(_literal_key(key), _literal_key(item)) for key, item in value.items()]
    elif kind is set:
        content = sorted(_literal_key(item) for item in value)
    elif kind in (str, bytes, bool, int, float, complex, type(None), type(Ellipsis)):
        content = repr(value)
    else:
        raise ValueError("non-literal default")
    return hashlib.sha256(json.dumps([kind.__name__, content]).encode()).hexdigest()


def probe_call(script, parameters=None):
    """Parse a source function invocation into a formatting-independent identity."""
    try:
        statement, output = ast.parse(script).body
        if (not isinstance(statement, ast.ImportFrom) or statement.level or not statement.module
                or len(statement.names) != 1 or statement.names[0].name == "*"
                or not isinstance(output, ast.Expr)):
            raise ValueError
        imported = statement.names[0]
        printer = output.value
        if (not isinstance(printer, ast.Call) or not isinstance(printer.func, ast.Name)
                or printer.func.id != "print" or len(printer.args) != 1 or printer.keywords):
            raise ValueError
        call = printer.args[0]
        if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
                or call.func.id != (imported.asname or imported.name)
                or any(keyword.arg is None for keyword in call.keywords)
                or len({keyword.arg for keyword in call.keywords}) != len(call.keywords)):
            raise ValueError
        args = [ast.literal_eval(argument) for argument in call.args]
        kwargs = {keyword.arg: ast.literal_eval(keyword.value) for keyword in call.keywords}
    except (SyntaxError, ValueError, TypeError, RecursionError):
        raise StageBlocked("reproducer must print a direct source function call with literal arguments",
                           "NotReproduced") from None
    call.func.id = "target"
    if parameters is not None:
        try:
            signature = inspect.Signature([
                inspect.Parameter(name, kind, default=default if has_default else inspect.Parameter.empty)
                for name, kind, has_default, default in parameters
            ])
            bound = signature.bind(*(_literal_key(arg) for arg in args),
                                   **{name: _literal_key(value) for name, value in kwargs.items()})
            bound.apply_defaults()
        except (TypeError, ValueError, RecursionError):
            pass
        else:
            # Keyword order is observable when a function collects **kwargs.
            return statement.module, imported.name, [
                (name, list(value.items()) if isinstance(value, dict) else value)
                for name, value in bound.arguments.items()
            ]
    return statement.module, imported.name, ast.unparse(call)


def _call_identity(target, source, path, args, kwargs):
    code = target.__code__
    name = code.co_name
    module = sys.modules.get(target.__module__)
    definition = pathlib.Path(source) / path
    supported = False
    if (code.co_qualname == name and not target.__closure__ and module
            and vars(module) is target.__globals__ and getattr(module, name, None) is target
            and getattr(module, "__file__", None)
            and pathlib.Path(module.__file__).resolve() == definition):
        matches = [node for node in ast.parse(definition.read_bytes()).body
                   if isinstance(node, ast.FunctionDef) and node.name == name]
        supported = (len(matches) == 1 and not matches[0].decorator_list
                     and matches[0].lineno == code.co_firstlineno)
    bound = inspect.signature(target, follow_wrapped=False).bind(*args, **kwargs)
    bound.apply_defaults()
    try:
        arguments = [[key, _literal_key(value)] for key, value in bound.arguments.items()]
    except (ValueError, RecursionError):
        arguments = None
    return {"path": path, "name": code.co_qualname, "line": code.co_firstlineno,
            "module": target.__module__, "supported": supported and arguments is not None,
            "bound": arguments}


def probe_program(script, paths, source, *, signature=False, same_target_as=None, identity_only=False):
    """Build a trusted invocation of a source function with literal inputs."""
    module, name, call = probe_call(script)
    invocation = (
        "import importlib, inspect, json, pathlib, sys\n"
        f"sys.path.insert(0, {str(source)!r})\n"
        f"target = getattr(importlib.import_module({module!r}), {name!r})\n"
        "if (not inspect.isfunction(target) or inspect.isgeneratorfunction(target)\n"
        "        or inspect.iscoroutinefunction(target) or inspect.isasyncgenfunction(target)):\n"
        "    raise SystemExit('probe target must be a synchronous Python function')\n"
        f"path = pathlib.Path(target.__code__.co_filename).resolve().relative_to({str(source)!r}).as_posix()\n"
        f"if path not in {tuple(paths)!r}:\n"
        "    raise SystemExit('probe target is outside the affected source paths')\n"
    )
    if signature:
        if same_target_as is not None:
            other_module, other_name = same_target_as
            invocation += (
                f"if target is not getattr(importlib.import_module({other_module!r}), {other_name!r}):\n"
                "    raise SystemExit('probes refer to different functions')\n"
            )
        return invocation + (
            "if getattr(target, '__signature__', None) is not None:\n"
            "    raise SystemExit('probe target overrides its signature')\n"
            "import hashlib\n"
            + inspect.getsource(_literal_key)
            + "def default_key(p):\n"
            "    try:\n"
            "        return _literal_key(p.default)\n"
            "    except (ValueError, RecursionError):\n"
            "        return None\n"
            "print(json.dumps([(p.name, p.kind, p.default is not p.empty, default_key(p))\n"
            "                  for p in inspect.signature(target, follow_wrapped=False).parameters.values()]))\n"
        )
    program = invocation + (
        "import ast, hashlib\n"
        + inspect.getsource(_literal_key)
        + inspect.getsource(_call_identity)
        + "if getattr(target, '__signature__', None) is not None:\n"
        "    raise SystemExit('probe target overrides its signature')\n"
        "def capture(*args, **kwargs):\n"
        f"    identity = _call_identity(target, {str(source)!r}, path, args, kwargs)\n"
        "    print(json.dumps(dict(identity=identity)), flush=True)\n"
    )
    if not identity_only:
        program += "    print(json.dumps(dict(stdout=str(target(*args, **kwargs)) + '\\n')))\n"
    return program + call.replace("target(", "capture(", 1) + "\n"


def probe_parameters(exit_code, stdout, stderr, timeout):
    if exit_code == 0 and not stderr.strip() and not timeout and len(stdout) <= 16384:
        try:
            parameters = json.loads(stdout)
        except ValueError:
            return None
        if isinstance(parameters, list):
            return parameters
    return None


def probe_evidence(script, command, cwd, exit_code, stdout, stderr, timeout):
    evidence = {"command": command, "cwd": cwd, "exit_code": exit_code, "stdout": "",
                "stderr": stderr[:16384], "timeout": timeout,
                "harness_sha": hashlib.sha256(script.encode()).hexdigest()}
    # The first record is flushed before invocation, including when the command times out.
    if len(stdout) <= 16384:
        first, _, rest = stdout.partition("\n")
        try:
            identity = json.loads(first)["identity"]
            if isinstance(identity["path"], str):
                evidence.update(identity=identity, observed_path=identity["path"])
            if exit_code == 0 and not timeout and rest.strip():
                result = json.loads(rest)
                if isinstance(result["stdout"], str):
                    evidence["stdout"] = result["stdout"]
        except (ValueError, KeyError, TypeError):
            pass
    return evidence


def profile_environment(profile, env):
    key = profile.effective_api_key_env if isinstance(profile, AcpProfile) else profile.api_key_env
    return {key: env[key]} if key and key in env else {}


class _DeadlineInterrupt(KeyboardInterrupt):
    """Interrupt subprocess context managers without waiting for their children."""


@contextmanager
def deadline_at(deadline):
    """The SDK ACP timeout is inactivity-based; bound the entire dispatch as well."""
    remaining = deadline - time.time()
    if remaining <= 0:
        raise StageBlocked("discovery deadline exhausted", "DiscoveryDeadline")

    def expired(*_):
        raise _DeadlineInterrupt

    try:
        previous = signal.signal(signal.SIGALRM, expired)
    except (AttributeError, ValueError):
        raise StageBlocked("discovery must run in a scheduler process", "IsolationUnavailable") from None
    started = time.monotonic()
    old_time, old_interval = signal.setitimer(signal.ITIMER_REAL, remaining)
    try:
        yield
    except _DeadlineInterrupt:
        raise StageBlocked("discovery deadline exhausted", "DiscoveryDeadline") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, max(0, old_time - (time.monotonic() - started)), old_interval)
        signal.signal(signal.SIGALRM, previous)


def model_proof(metadata, conversation_id):
    proof = metadata.get("model_proof") or {}
    source = proof.get("source")
    model = proof.get("model")
    if (isinstance(model, str) and 0 < len(model.strip()) <= 256
            and conversation_id and proof.get("conversation_id") == conversation_id
            and source in ("openai-chat", "openai-responses", "anthropic-chat")
            and isinstance(proof.get("response_id"), str) and 0 < len(proof["response_id"]) <= 256):
        return proof
    return None


def _final_response_id(events):
    from openhands.sdk.event import ActionEvent, MessageEvent
    from openhands.sdk.tool.builtins.finish import FinishAction, FinishTool

    # Keep selection aligned with SDK get_agent_final_response, including an empty finish.
    empty_finish = False
    for event in reversed(events):
        if isinstance(event, ActionEvent) and event.source == "agent" and event.tool_name == FinishTool.name:
            if empty_finish or not isinstance(event.action, FinishAction):
                break
            if event.action.message:
                return event.llm_response_id
            empty_finish = True
        elif isinstance(event, MessageEvent):
            if event.source == "agent":
                return event.llm_response_id
            if empty_finish and event.source == "user":
                break
    return None


class _CompletionModel:
    def __init__(self, llm):
        self.llm = llm.model_copy(update={"usage_id": f"discovery-{uuid.uuid4().hex}",
                                          "log_completions_to_file": True})
        self.reports = {}
        self.changed = Condition()
        self.overflow = False

    def observe(self, event):
        from openhands.sdk.event.llm_completion_log import LLMCompletionLogEvent

        if (not isinstance(event, LLMCompletionLogEvent) or event.usage_id != self.llm.usage_id
                or len(event.log_data) > 2_000_000):
            return
        try:
            response = json.loads(event.log_data)["response"]
            response_id, model = response["id"], response.get("model")
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        if not isinstance(response_id, str) or not 0 < len(response_id) <= 256:
            return
        model = model if isinstance(model, str) and 0 < len(model.strip()) <= 256 else None
        with self.changed:
            if response_id in self.reports and self.reports[response_id] != model:
                self.reports[response_id] = None
            elif len(self.reports) < 128:
                self.reports[response_id] = model
            elif response_id not in self.reports:
                self.overflow = True
            self.changed.notify_all()

    def switch(self, workspace, conversation_id):
        from openhands.sdk.utils.pydantic_secrets import client_context

        response = workspace.client.post(f"/api/conversations/{conversation_id}/switch_llm", json={
            "llm": self.llm.model_dump(mode="json", context=client_context("plaintext")),
        })
        response.raise_for_status()

    def proof(self, conversation, deadline):
        provider = self.llm._provider_info
        if not provider or provider.name not in ("openai", "anthropic"):
            return None
        responses = self.llm.uses_responses_api()
        if responses and provider.name != "openai":
            return None
        source = f"{provider.name}-{'responses' if responses else 'chat'}"
        response_id = _final_response_id(conversation.state.events)
        if not response_id:
            return None
        with self.changed:
            self.changed.wait_for(lambda: response_id in self.reports or self.overflow,
                                  timeout=max(0, min(2, deadline - time.time())))
            model = None if self.overflow else self.reports.get(response_id)
        if model:
            return {"model": model, "source": source, "response_id": response_id,
                    "conversation_id": str(conversation.id)}


_BLOCKED_CODES = FALLBACK_CODES | {
    "ApiAuthRequired", "Blocked", "ConversationRunError", "DiscoveryDeadline",
    "InvalidFinding", "IsolationUnavailable", "ModelConflict", "ModelIdentityMissing", "ModelMismatch",
}


def _worker_error(exc, profile, dispatch):
    payload = {"provider_failure": False, "code": "IsolationUnavailable"}
    if isinstance(exc, ProviderFailure) and isinstance(profile, AcpProfile):
        if (type(exc.code) is str and exc.code in PROVIDER_REASONS
                and type(exc.transient) is bool and type(exc.sdk_retried) is bool):
            payload.update(provider_failure=True, code=exc.code, transient=exc.transient,
                           sdk_retried=exc.sdk_retried)
            for key in ("reset_at", "retry_after"):
                value = timing(getattr(exc, key))
                if value is not None:
                    payload[key] = value
    elif isinstance(exc, StageBlocked) and type(exc.code) is str and exc.code in _BLOCKED_CODES:
        payload["code"] = exc.code
    if not dispatch.started:
        payload["contributed"] = False
    return payload


def _decode_error(payload, profile):
    invalid = StageBlocked("invalid isolated worker response", "IsolationUnavailable")
    if (type(payload) is not dict or type(payload.get("code")) is not str
            or type(payload.get("provider_failure")) is not bool
            or payload.get("contributed", False) is not False):
        return invalid
    code = payload["code"]
    extra = payload.keys() - {"code", "provider_failure", "contributed"}
    if payload["provider_failure"]:
        if (not isinstance(profile, AcpProfile) or code not in PROVIDER_REASONS
                or extra - {"transient", "sdk_retried", "reset_at", "retry_after"}
                or type(payload.get("transient")) is not bool or type(payload.get("sdk_retried")) is not bool):
            return invalid
        error = ProviderFailure(PROVIDER_REASONS[code], code, transient=payload["transient"],
                                sdk_retried=payload["sdk_retried"], reset_at=timing(payload.get("reset_at")),
                                retry_after=timing(payload.get("retry_after")))
    elif not extra and code in _BLOCKED_CODES:
        error = StageBlocked("isolated SDK role failed", code)
    else:
        return invalid
    if "contributed" in payload:
        error.stage_metadata = {"model": None, "models": [], "contributed": False}
    return error


def _remote_turn(connection, host, key, profile_name, profile, env, prompt, model, iterations, deadline):
    """Spawn a fresh SDK client; the parent owns and destroys its sandbox."""
    from openhands.sdk import Conversation
    from openhands.sdk.workspace import RemoteWorkspace
    dispatch = RemoteDispatch()
    label = f"{profile.kind}:{profile_name}"
    try:
        with agent_environment(env):
            workspace = RemoteWorkspace(host=host, api_key=key, working_dir=SCRATCH)
            executor = (ApiExecutor if profile.kind == "api" else AcpExecutor)(profile_name, profile, env=env)
            agent = (executor.build_agent(model, remote=True) if isinstance(executor, AcpExecutor)
                     else executor.build_agent(model))
            if isinstance(executor, ApiExecutor):
                # Local telemetry callbacks do not survive remote agent serialization.
                for llm in agent.get_all_llms():
                    llm.log_completions_to_file = False
            completion = _CompletionModel(agent.llm) if isinstance(executor, ApiExecutor) else None
            conversation = Conversation(agent=agent, workspace=workspace, visualizer=None,
                                        callbacks=[completion.observe] if completion else None,
                                        max_iteration_per_run=iterations,
                                        secrets=executor.secrets() if isinstance(executor, AcpExecutor) else None)
            try:
                if completion:
                    completion.switch(workspace, conversation.id)
                result = _drive(conversation, prompt, lambda cid: connection.send(("conversation", cid)),
                                label, None, remote=dispatch)
                # Stock ACP can echo the requested alias even after a live refresh.
                # It exports no adapter selection/update evidence bound to this turn.
                proof = completion.proof(conversation, deadline) if completion else None
                result.metadata["model_proof"] = proof
                if proof:
                    # The read-only discovery artifact is this response's submitted claim.
                    result.metadata.update(model=proof["model"], models=[proof["model"]])
                if len(result.output) > 65536:
                    raise StageBlocked("discovery output exceeds limit", "InvalidFinding")
                connection.send(("result", result))
            finally:
                conversation.close()
    except BaseException as exc:
        classified = _classify(exc, label, remote=True)
        connection.send(("error", _worker_error(classified, profile, dispatch)))
    finally:
        connection.close()


class DiscoverySandbox:
    """Fresh upstream Agent Server per role/probe, with one read-only source mount."""

    def __init__(self, source, policy, deadline, env):
        self.source, self.policy, self.deadline, self.env = Path(source).resolve(), policy, deadline, env

    @contextmanager
    def workspace(self):
        from openhands.workspace import DockerWorkspace
        # No home, credentials, sockets, or writable host directories are mounted.
        # Do not forward ambient OH_SECRET_KEY/session keys or provider credentials.
        with deadline_at(self.deadline), agent_environment({"PATH": self.env.get("PATH", "/usr/bin:/bin")}):
            try:
                workspace = DockerWorkspace(
                    server_image=self.policy.server_image, working_dir=SCRATCH, forward_env=[],
                    volumes=[f"{self.source}:/source:ro"], detach_logs=False,
                    health_check_timeout=max(.1, self.deadline - time.time()),
                )
            except StageBlocked:
                raise
            except Exception:
                raise StageBlocked("read-only SDK Docker workspace unavailable", "IsolationUnavailable") from None
            try:
                result = workspace.execute_command(f"mkdir -p {SCRATCH}", cwd="/workspace",
                                                   timeout=self.remaining())
                if result.exit_code:
                    raise StageBlocked("cannot prepare isolated scratch", "IsolationUnavailable")
                yield workspace
            finally:
                workspace.cleanup()

    def remaining(self):
        seconds = self.deadline - time.time()
        if seconds <= 0:
            raise StageBlocked("discovery deadline exhausted", "DiscoveryDeadline")
        return seconds

    def executor(self, name, profile, env):
        outer = self

        class IsolatedExecutor:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir=None):
                if isinstance(profile, AcpProfile) and profile.auth == "native":
                    raise StageBlocked("discovery ACP requires isolated API-key auth; host login is not mounted",
                                       "IsolationUnavailable")
                credentials = profile_environment(profile, env)
                if (isinstance(profile, AcpProfile) or profile.api_key_env) and not credentials:
                    raise StageBlocked(f"the {name} profile API key is missing", "ApiKeyMissing")
                with outer.workspace() as remote:
                    ctx = multiprocessing.get_context("spawn")
                    parent, child = ctx.Pipe(duplex=False)
                    worker = ctx.Process(target=_remote_turn, args=(
                        child, remote.host, remote.api_key, name, profile, credentials,
                        prompt, model, outer.policy.max_iterations, outer.deadline,
                    ))
                    # The worker inherits no publisher, provider, or host login environment.
                    with agent_environment({"PATH": env.get("PATH", "/usr/bin:/bin")}):
                        worker.start()
                    child.close()
                    try:
                        while parent.poll(outer.remaining()):
                            message = parent.recv()
                            if type(message) is not tuple or len(message) != 2:
                                raise StageBlocked("invalid isolated worker response", "IsolationUnavailable")
                            kind, value = message
                            if kind == "conversation" and isinstance(value, str):
                                on_conversation(value)
                            elif kind == "result" and isinstance(value, StageResult):
                                return value
                            else:
                                raise _decode_error(value if kind == "error" else None, profile)
                        raise StageBlocked("discovery deadline exhausted", "DiscoveryDeadline")
                    except EOFError:
                        raise StageBlocked("isolated SDK worker exited without a result", "IsolationUnavailable") from None
                    finally:
                        if worker.is_alive():
                            worker.terminate()
                        worker.join(timeout=2)
                        if worker.is_alive():
                            worker.kill()
                            worker.join()
                        parent.close()
        return IsolatedExecutor()

    def _probe(self, program):
        with self.workspace() as remote:
            command = "python -I -B -c " + shlex.quote(program)
            return command, remote.execute_command(command, cwd="/source", timeout=self.remaining())

    def parameters(self, script, paths, *, same_target_as=None):
        _, result = self._probe(probe_program(script, paths, "/source", signature=True,
                                              same_target_as=same_target_as))
        if result.timeout_occurred:
            raise StageBlocked("trusted signature probe timed out", "ProbeTimeout")
        return probe_parameters(result.exit_code, result.stdout, result.stderr, result.timeout_occurred)

    def reproduce(self, script, paths, *, identity_only=False):
        command, result = self._probe(probe_program(script, paths, "/source", identity_only=identity_only))
        return probe_evidence(script, command, "/source", result.exit_code,
                              result.stdout, result.stderr, result.timeout_occurred)
