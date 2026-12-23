"""Real SDK registry/log events and OpenAI transformation feed discovery admission."""
import json
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest
from litellm import ModelResponse
from litellm.llms.openai.openai import OpenAIGPTConfig
from openhands.sdk import LLM, Message, TextContent
from openhands.sdk.conversation.conversation_stats import ConversationStats
from openhands.sdk.event import MessageEvent
from openhands.sdk.event.llm_completion_log import LLMCompletionLogEvent
from openhands.sdk.llm.llm_registry import LLMRegistry
from openhands.sdk.llm.utils.metrics import Metrics
from openhands.sdk.conversation.state import ConversationExecutionStatus

from test_delivery import delivery
from test_autofix import autofix, CANDIDATE, VERIFICATION
from test_autofix_recovery import reopen
from oh_factory.discovery import _remote_turn, profile_environment
from oh_factory.errors import StageBlocked


@pytest.fixture
def api_boundary(autofix, monkeypatch):
    f, sandbox, _, _, _ = autofix
    conversations, switches, pipes = {}, [], []
    behavior = {"hunter": "provider-hunter", "verifier": "provider-verifier"}
    for role in ("hunter", "verifier"):
        profile = f.c.config.profiles[role]
        profile.model = f"openai/requested-{role}"
        profile.base_url = "http://completion.fixture.invalid/v1"
        profile.api_key_env = f"FIXTURE_{role.upper()}"
        f.c.agent_env[profile.api_key_env] = f"credential-only-{role}"

    class Client:
        def post(self, path, *, json):
            cid = path.split("/")[-2]
            conversation = conversations[cid]
            assert path == f"/api/conversations/{cid}/switch_llm"
            assert conversation.prompt is None  # Switch before any prompt or completion.
            llm = LLM.model_validate(json["llm"])
            assert llm.api_key.get_secret_value() == f"credential-only-{conversation.role}"
            assert llm.log_completions_to_file is True
            assert conversation.agent.llm.log_completions_to_file is False
            conversation.registry.add(llm)
            conversation.switched = llm
            switches.append((conversation.role, llm.usage_id))
            return SimpleNamespace(raise_for_status=lambda: None)

    class Conversation:
        def __init__(self, *, agent, workspace, callbacks, **kwargs):
            assert kwargs["visualizer"] is None
            self.id = uuid.uuid4()
            self.agent = agent
            self.role = "hunter" if agent.llm.model.endswith("hunter") else "verifier"
            self.prompt, self.closed = None, False
            self.events = []
            self.execution_status = ConversationExecutionStatus.IDLE
            self.registry = LLMRegistry()
            def streamed(filename, data, usage_id, model):
                event = LLMCompletionLogEvent(filename=filename, log_data=data, usage_id=usage_id, model_name=model)
                for callback in callbacks:
                    callback(event)
            self.registry.set_log_completions_callback(streamed)
            conversations[str(self.id)] = self
        @property
        def state(self):
            return self
        def send_message(self, prompt):
            assert hasattr(self, "switched")
            self.prompt = prompt
        def run(self):
            output = json.dumps(sandbox.candidates if self.role == "hunter" else sandbox.verification)
            response_id = f"wire-{self.id}"
            wire = {"id": response_id, "object": "chat.completion", "created": 0,
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": output}}]}
            if behavior[self.role] is not None:
                wire["model"] = behavior[self.role]
            response = OpenAIGPTConfig().transform_response(
                model=self.switched.model, raw_response=httpx.Response(200, json=wire),
                model_response=ModelResponse(),
                logging_obj=SimpleNamespace(post_call=lambda **kw: None, model_call_details={}),
                request_data={}, messages=[], optional_params={}, litellm_params={}, encoding=None)
            assert response.model == behavior[self.role]  # Never an inferred configured model.
            self.switched.telemetry._req_ctx["log_only"] = "completion-log-only-sentinel"
            self.switched.telemetry.log_llm_call(response, cost=None)
            metrics = Metrics(model_name="untrusted-metrics-model")
            metrics.add_token_usage(11, 2, 0, 0, 4096, response_id)
            metrics.add_cost(0.25)
            self.conversation_stats = ConversationStats(usage_to_metrics={self.switched.usage_id: metrics})
            self.events.append(MessageEvent(source="agent", llm_response_id=response_id,
                llm_message=Message(role="assistant", content=[TextContent(text=output)])))
            self.execution_status = ConversationExecutionStatus.FINISHED
        def close(self):
            self.closed = True

    monkeypatch.setattr("openhands.sdk.Conversation", Conversation)
    monkeypatch.setattr("openhands.sdk.workspace.RemoteWorkspace", lambda **kw: SimpleNamespace(client=Client()))
    def executor(self, name, profile, env):
        class Role:
            def run_stage(self, prompt, workspace, model, on_conversation, persistence_dir=None):
                values = []
                pipe = SimpleNamespace(send=values.append, close=lambda: None)
                _remote_turn(pipe, "http://server.fixture.invalid", "workspace-only-key", name, profile,
                             profile_environment(profile, env), prompt, model, 3, time.time() + 10)
                pipes.extend(values)
                for kind, value in values:
                    if kind == "conversation":
                        on_conversation(value)
                    elif kind == "result":
                        return value
                    elif kind == "error":
                        raise StageBlocked("fixture remote failed", value)
                pytest.fail("remote turn produced no result")
        return Role()
    monkeypatch.setattr(sandbox, "executor", executor)
    return autofix, behavior, conversations, switches, pipes


@pytest.mark.parametrize("missing", [False, True])
def test_discover_uses_switched_response_backed_identity_without_host_logs(api_boundary, tmp_path, missing):
    autofix, behavior, conversations, switches, pipes = api_boundary
    f = autofix[0]
    if missing:
        behavior["verifier"] = None
    scan = f.discover()
    finding, = f.store.findings("demo")
    assert finding["status"] == ("rejected" if missing else "verified")
    if missing:
        assert finding["error_code"] == "ModelConflict"
    else:
        assert finding["hunter_proof"]["model"] == "provider-hunter"
        assert finding["evidence"]["verifier_proof"]["model"] == "provider-verifier"
        assert finding["hunter_proof"]["source"] == "openai-chat"
        assert finding["evidence"]["verifier_proof"]["response_id"].startswith("wire-")
        for role, model in behavior.items():
            row = f.store.db.execute("SELECT * FROM stages WHERE role=?", (role,)).fetchone()
            assert json.loads(row["tokens"])["prompt_tokens"] == 11 and row["cost"] == 0.25
            assert row["model"] == model and json.loads(row["models"]) == [model]
    assert len(switches) == 2 and all(c.closed for c in conversations.values())
    persisted = f.store.db.serialize()
    for forbidden in (b"credential-only-", b"completion-log-only-sentinel", b"workspace-only-key"):
        assert forbidden not in persisted and forbidden.decode() not in repr(pipes)
    assert not list(tmp_path.rglob("*completion*.json"))


def test_same_configured_api_profile_can_retry_only_new_independent_wire_model(api_boundary):
    autofix, behavior, conversations, switches, pipes = api_boundary
    f = autofix[0]
    f.policy.max_verifications = f.policy.max_outstanding = 1
    behavior["verifier"] = behavior["hunter"]
    first = f.discover()
    fingerprint, = first["findings"]
    assert f.store.finding(fingerprint)["error_code"] == "ModelConflict"
    configured = f.c.config.profiles["verifier"].model
    autofix = reopen(autofix)
    f = autofix[0]
    behavior["verifier"] = "corrected-provider-verifier"
    second = f.discover()
    finding = f.store.finding(fingerprint)
    assert second["attempts"] == 1 and finding["status"] == "verified"
    assert f.c.config.profiles["verifier"].model == configured
    assert finding["evidence"]["verifier_proof"]["model"] == "corrected-provider-verifier"
    budget = finding["verification_budgets"][finding["source_sha"]]["attempts"]
    assert len(budget) == 2 and budget[0]["error_code"] == "ModelConflict"
    assert all(c.closed for c in conversations.values())


@pytest.mark.parametrize("case", ["absent-id", "mismatched-id", "wrong-usage", "conflicting-models", "missing-model", "finish", "empty-finish"])
def test_completion_proof_correlates_only_final_response_and_role(case):
    from openhands.sdk.event import ActionEvent
    from openhands.sdk.tool.builtins.finish import FinishAction, FinishTool
    from oh_factory.discovery import _CompletionModel
    capture = _CompletionModel(LLM(model="openai/requested", api_key="fixture-only", base_url="http://fixture.invalid/v1"))
    events = [MessageEvent(source="agent", llm_response_id="answer", llm_message=Message(role="assistant", content=[TextContent(text="answer")]))]
    response_id = None if case == "absent-id" else "other" if case == "mismatched-id" else "answer"
    data = {"response": {"id": response_id, "model": None if case == "missing-model" else "wire-model"}}
    def report(data, usage=None):
        capture.observe(LLMCompletionLogEvent(filename="fixture", log_data=json.dumps(data),
            usage_id=usage or capture.llm.usage_id, model_name="configured-only"))
    report(data, "unrelated-role" if case == "wrong-usage" else None)
    if case == "conflicting-models":
        report({"response": {"id": "answer", "model": "conflicting-wire-model"}})
    if case in ("finish", "empty-finish"):
        events.append(ActionEvent(source="agent", thought=[], action=FinishAction(message="done" if case == "finish" else ""),
            tool_name=FinishTool.name, tool_call_id="call", tool_call={"id": "call", "name": FinishTool.name, "arguments": "{}", "origin": "completion"},
            llm_response_id="finish-answer"))
        if case == "finish":
            report({"response": {"id": "finish-answer", "model": "finish-wire-model"}})
    proof = capture.proof(SimpleNamespace(id="fixture-conversation", state=SimpleNamespace(events=events)), time.time())
    if case == "finish":
        assert proof["model"] == "finish-wire-model" and proof["response_id"] == "finish-answer"
    elif case == "empty-finish":
        assert proof["model"] == "wire-model" and proof["response_id"] == "answer"
    else:
        assert proof is None


def test_response_backed_api_roles_reacquire_after_auth_checkpoint(api_boundary, monkeypatch):
    from test_autofix_recovery import test_post_review_auth_checkpoint_recovers_at_one_slot
    autofix = api_boundary[0]
    test_post_review_auth_checkpoint_recovers_at_one_slot(autofix, monkeypatch, False, "issue")


def test_response_backed_api_roles_refresh_moved_implementation(api_boundary):
    from test_autofix_recovery import test_linked_public_call_moves_only_within_recorded_and_current_scope
    test_linked_public_call_moves_only_within_recorded_and_current_scope(api_boundary[0], "recorded")


def _acp_turn(profile):
    values = []
    pipe = SimpleNamespace(send=values.append, close=lambda: None)
    _remote_turn(pipe, "http://server.fixture.invalid", "workspace-private", "test", profile,
                 {"OPENAI_API_KEY": "provider-private"}, "check", profile.model, 3, time.time() + 30)
    return values[-1]


@pytest.fixture
def acp_profile():
    from conftest import fixture_command
    from oh_factory.config import AcpProfile
    return AcpProfile(kind="acp", provider="codex", command=fixture_command("--accepted-alias"),
                      model="backup-alias", auth="api_key", startup_timeout=12, prompt_timeout=17)


def test_stock_creation_post(acp_profile, monkeypatch):
    import subprocess
    import sys
    from oh_factory.executors import AcpExecutor, VerifiedACPAgent

    requests = []
    def capture(self, request, **kwargs):
        requests.append(request)
        raise RuntimeError("stop before network")
    monkeypatch.setattr(httpx.Client, "send", capture)
    _acp_turn(acp_profile)
    request, = requests
    assert request.method == "POST" and request.url.path.rstrip("/") == "/api/conversations"
    assert b"provider-private" not in request.content and b"workspace-private" not in request.content
    data = json.loads(request.content)
    agent = data["agent"]
    assert data["initial_message"] is None
    assert agent["kind"] == "ACPAgent"
    assert agent["acp_model"] == "backup-alias" and agent["acp_server"] == "codex"
    assert agent["acp_command"] == acp_profile.argv
    assert (agent["acp_startup_timeout"], agent["acp_prompt_timeout"]) == (12, 17)
    local = AcpExecutor("test", acp_profile).build_agent(None)
    assert isinstance(local, VerifiedACPAgent)
    old = dict(data, agent=local.model_dump(mode="json"))
    subprocess.run([sys.executable, "-I", "-c", """
import json, sys
from openhands.agent_server.models import StartConversationRequest
from pydantic import ValidationError
new, old = json.load(sys.stdin)
StartConversationRequest.model_validate_json(json.dumps(new))
try:
    StartConversationRequest.model_validate_json(json.dumps(old))
except ValidationError:
    pass
else:
    raise AssertionError("stock server accepted factory subclass")
"""], input=json.dumps([data, old]), text=True, check=True)


def test_accepted_backup_alias_cannot_prove_independence(acp_profile, monkeypatch, tmp_path, autofix):
    from openhands.sdk import Conversation
    from oh_factory.discovery import model_proof
    observed = []

    def local_transport(*, agent, **kwargs):
        conversation = Conversation(agent=agent, workspace=str(tmp_path), visualizer=None)
        close = conversation.close
        def finish():
            observed.append(agent.current_model_id)
            close()
            agent.close()
        return SimpleNamespace(id=conversation.id, agent=agent, send_message=conversation.send_message,
                               run=conversation.run, state=conversation.state, close=finish)
    monkeypatch.setattr("openhands.sdk.Conversation", local_transport)
    monkeypatch.setattr("openhands.sdk.workspace.RemoteWorkspace", lambda **kw: None)
    kind, result = _acp_turn(acp_profile)
    assert kind == "result" and "fake-default" in result.output
    assert observed == ["backup-alias"] and result.metadata["models"] == [None]
    assert model_proof(result.metadata, result.conversation_id) is None
    legacy = dict(source="acp-live", model="backup-alias", conversation_id=result.conversation_id)
    assert model_proof({"model_proof": legacy}, result.conversation_id) is None

    # Use the accepted alias as the actual backup of an unavailable verifier.
    from oh_factory.fallback import ProviderFailure
    factory, sandbox, *_ = autofix
    profiles = factory.c.config.profiles
    sandbox.models["hunter"] = "fake-default"
    profiles["verifier"] = acp_profile.model_copy(update={"model": "primary", "fallback": ["backup"]})
    profiles["backup"] = acp_profile
    original = sandbox.executor
    built = []

    def executor(self, name, profile, env):
        built.append(name)
        if name == "hunter":
            return original(self, name, profile, env)

        def run(prompt, workspace, model, on_conversation, persistence_dir):
            if name == "verifier":
                error = ProviderFailure("quota", "UsageLimit")
                error.stage_metadata = {"contributed": False}
                raise error
            on_conversation(result.conversation_id)
            return result
        return SimpleNamespace(run_stage=run)

    monkeypatch.setattr(sandbox, "executor", executor)
    factory.discover()
    finding, = factory.store.findings("demo")
    assert built == ["hunter", "verifier", "backup"]
    assert finding["error_code"] == "ModelConflict" and not sandbox.probes


def _controlled_turn(monkeypatch, profile, failure, phase="run"):
    from openhands.sdk.conversation.exceptions import ConversationRunError
    from openhands.sdk.conversation.impl.remote_conversation import RemoteConversation
    from oh_factory.discovery import _decode_error

    class Events(list):
        def reconcile(self):
            pass

    class Controlled:
        def __init__(self, **kwargs):
            if phase == "setup":
                raise failure
            self.agent = SimpleNamespace(turn_started=False, current_model_id="backup-alias")
            self.id = uuid.uuid4()
            self.events = Events()
            self.execution_status = ConversationExecutionStatus.FINISHED
            self.state = self

        @property
        def conversation_stats(self):
            if phase != "oversized":
                raise ConnectionError("stats unavailable after failure")
            return None

        def send_message(self, prompt):
            if phase == "send":
                raise failure

        def run(self):
            if phase == "run":
                raise ConversationRunError(self.id, failure)
            if phase == "oversized":
                self.events.append(MessageEvent(source="agent", llm_message=Message(
                    role="assistant", content=[TextContent(text="x" * 65537)])))
                return
            self.events.append(failure)
            if phase == "status":
                remote = object.__new__(RemoteConversation)
                remote._id, remote._state = self.id, self
                remote._handle_conversation_status(ConversationExecutionStatus.ERROR.value)
        def close(self):
            pass
    monkeypatch.setattr("openhands.sdk.Conversation", Controlled)
    monkeypatch.setattr("openhands.sdk.workspace.RemoteWorkspace", lambda **kw: None)
    kind, payload = _acp_turn(profile)
    assert kind == "error" and "PRIVATE" not in repr(payload)
    assert ("contributed" in payload) == (phase in ("setup", "send"))
    return _decode_error(payload, profile)


@pytest.mark.parametrize("phase,rpc,data,code", [
    ("setup", -32603, {"codexErrorInfo": "usageLimitExceeded"}, "UsageLimit"),
    ("send", -32603, {"message": "You've hit your limit PRIVATE"}, "UsageLimit"),
    ("run", -32603, {"message": "You've hit your limit PRIVATE"}, "UsageLimit"),
    ("run", -32603, {"codexErrorInfo": "usageLimitExceeded"}, "UsageLimit"),
    ("run", -32603, {"codexErrorInfo": "PRIVATE", "errorKind": "overloaded_error"}, "ProviderUnavailable"),
    ("run", -32001, {"codexErrorInfo": "serverOverloaded"}, "ProviderUnavailable"),
    ("run", -32603, {"message": "unknown PRIVATE"}, "Blocked"),
])
def test_typed_worker_contract(monkeypatch, acp_profile, phase, rpc, data, code):
    from acp.exceptions import RequestError
    from oh_factory.fallback import ProviderFailure
    exc = RequestError(rpc, "PRIVATE", data)
    exc.stage_metadata = {"contributed": False}
    error = _controlled_turn(monkeypatch, acp_profile, exc, phase)
    assert error.code == code
    if code != "Blocked":
        assert isinstance(error, ProviderFailure)
        assert error.sdk_retried == (phase == "run" and rpc == -32603)
        assert error.transient == (code == "ProviderUnavailable")


@pytest.mark.parametrize("phase", ["status", "event"])
def test_lossy_events_block(monkeypatch, acp_profile, phase, tmp_path):
    from oh_factory.coordinator import Coordinator
    from oh_factory.state import StateStore
    from test_fallback import config
    from acp.exceptions import RequestError
    from openhands.sdk.agent.acp_agent import _acp_error_detail, _classify_acp_turn_error
    from openhands.sdk.event.conversation_error import ConversationErrorEvent
    from oh_factory.fallback import ProviderFailure
    quota = RequestError(-32603, "Internal error", {"message": "You've hit your limit PRIVATE"})
    rendered = _acp_error_detail(quota)
    failures = [quota, RuntimeError(rendered), RuntimeError("You've hit your " + "X" * 600),
                RuntimeError('{"codexErrorInfo":"usageLimitExceeded"}'), RuntimeError("PRIVATE usageLimitExceeded"),
                RuntimeError("content policy refusal")]
    for info in ("usageLimitExceeded", "serverOverloaded"):
        error = RequestError(-32603, "Internal error", {"message": "PRIVATE", "codexErrorInfo": info})
        assert info not in _acp_error_detail(error)
        failures.append(error)
    events = [ConversationErrorEvent(source="environment", code=_classify_acp_turn_error(e),
                                     detail=_acp_error_detail(e)) for e in failures]
    assert events[0].detail == events[1].detail and len(events[2].detail) == 500
    assert events[0].code == events[1].code == "ACPPromptError"
    assert events[0].classification == events[1].classification
    assert events[0].classification.kind == "config"
    cfg = config(tmp_path)
    store = StateStore(cfg.state_db)
    for index, event in enumerate(events):
        error = _controlled_turn(monkeypatch, acp_profile, event, phase)
        assert not isinstance(error, ProviderFailure)
        assert error.code == "ConversationRunError"
        built = []

        def build(name, *args):
            built.append(name)
            def fail(*args):
                raise error
            return SimpleNamespace(run_stage=fail)

        job = str(index)
        # Independent manual probes need disjoint roots while earlier attempts are uncertain.
        root = tmp_path / f"probe-{index}"
        root.mkdir()
        cfg.projects["demo"].workspace = str(root)
        row, = Coordinator(cfg, store, build, skip_preflight=True).run_job("demo", job, "task")
        assert built == ["primary"] and row.status == "blocked" and row.attempts == 1
        assert not row.fallback_reason and not store.circuits()
        assert store.contributing_models(job, "implement") == [None]
    assert "PRIVATE" not in "\n".join(store.db.iterdump())


def test_worker_rejects_ambiguous_inputs(acp_profile, monkeypatch):
    from oh_factory.discovery import _decode_error
    from oh_factory.fallback import ProviderFailure
    from oh_factory.config import ApiProfile
    good = dict(code="UsageLimit", provider_failure=True, transient=False, sdk_retried=False)
    for payload in ["UsageLimit", {}, dict(good, provider_failure=False), dict(good, transient=1),
                    dict(good, sdk_retried=None), dict(good, code="other"), dict(good, contributed=0),
                    dict(good, contributed="false"), dict(good, detail="PRIVATE")]:
        rejected = _decode_error(payload, acp_profile)
        assert rejected.code == "IsolationUnavailable" and not hasattr(rejected, "stage_metadata")
    assert _decode_error(good, ApiProfile(kind="api", model="x")).code == "IsolationUnavailable"
    for value in (-1, True, float("nan"), float("inf"), 10**500):
        failure = _decode_error(dict(good, reset_at=value, retry_after=value), acp_profile)
        assert isinstance(failure, ProviderFailure) and failure.reset_at is failure.retry_after is None
    for exc in [ConnectionError(), EOFError(), RuntimeError("PRIVATE")]:
        exc.code = "UsageLimit"
        assert _controlled_turn(monkeypatch, acp_profile, exc).code == "IsolationUnavailable"
    assert _controlled_turn(monkeypatch, acp_profile, None, "oversized").code == "InvalidFinding"
    explicit = ProviderFailure("PRIVATE", "ProviderUnavailable", transient=True,
                               sdk_retried=True, retry_after=15, reset_at=300)
    failure = _controlled_turn(monkeypatch, acp_profile, explicit, "setup")
    assert failure.sdk_retried and failure.retry_after == 15 and failure.reset_at == 300
    assert failure.stage_metadata["contributed"] is False
    auth = _controlled_turn(monkeypatch, acp_profile, StageBlocked("PRIVATE", "ACPAuthRequired"), "send")
    assert auth.code == "ACPAuthRequired" and not isinstance(auth, ProviderFailure)
