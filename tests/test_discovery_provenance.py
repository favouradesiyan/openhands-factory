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
from openhands.sdk.event import MessageEvent
from openhands.sdk.event.llm_completion_log import LLMCompletionLogEvent
from openhands.sdk.llm.llm_registry import LLMRegistry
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
