"""SDK API fallback with mocked LiteLLM transport; never a provider request."""
import json
from pathlib import Path

import pytest
from litellm import ModelResponse
from litellm.exceptions import APIConnectionError, BudgetExceededError
from openhands.sdk import Message, TextContent
from openhands.sdk.event import MessageEvent
from openhands.sdk.conversation.state import ConversationExecutionStatus

from conftest import StubConversation
from oh_factory.config import FactoryConfig
from oh_factory.coordinator import Coordinator
from oh_factory.executors import ApiExecutor
from oh_factory.state import StateStore


class ApiConversation(StubConversation):
    def run(self):
        response = self.agent.llm.completion(messages=[Message(role="user", content=[TextContent(text="task")])])
        self.events.append(MessageEvent(source="agent", llm_message=response.message))
        self.execution_status = ConversationExecutionStatus.FINISHED


def setup(tmp_path, monkeypatch, transport):
    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", transport)
    (tmp_path / "manual").mkdir(exist_ok=True)
    cfg = FactoryConfig.model_validate({
        "state_db": str(tmp_path / "state.db"),
        "profiles": {name: {"kind": "api", "model": f"openai/{name}",
                           "api_key_env": f"{name.upper()}_KEY", **({"fallback": ["second", "third"]} if name == "first" else {})}
                     for name in ("first", "second", "third")},
        "projects": {"demo": {"roles": {"implement": "first"}, "workspace": str(tmp_path / "manual"),
            "stages": [{"name": "implement", "role": "implement", "prompt": "{task}"}]}},
    })
    def factory(name, profile, env):
        return ApiExecutor(name, profile, ApiConversation, env)
    env = {f"{name.upper()}_KEY": f"fixture-key-{name}" for name in cfg.profiles}
    store = StateStore(cfg.state_db)
    return cfg, store, Coordinator(cfg, store, factory, env=env)


def response(model):
    return ModelResponse(model=model, choices=[{"message": {"role": "assistant", "content": "VERDICT: APPROVE"},
                                               "finish_reason": "stop"}],
                         usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})


def transient():
    return APIConnectionError(message="fixture connection", llm_provider="openai", model="first")


def test_sdk_per_call_fallback_records_actual_model_and_keeps_keys_off_disk(tmp_path, monkeypatch):
    calls = []
    def transport(**kw):
        calls.append(kw["model"])
        assert kw["api_key"] == f"fixture-key-{kw['model']}"
        if kw["model"] == "first":
            raise transient()
        return response("second")
    cfg, store, coordinator = setup(tmp_path, monkeypatch, transport)
    monkeypatch.setattr("time.sleep", lambda delay: None)
    row = coordinator.run_job("demo", "j", "task")[0]
    assert row.status == "completed", row.error
    assert (row.configured_profile, row.profile, row.model) == ("first", "second", "second")
    assert "APIConnectionError" in row.fallback_reason
    assert json.loads(row.models) == ["second"]
    assert calls.index("second") > 0 and calls[-1] == "second"
    assert not list(tmp_path.rglob("candidate-*.json"))
    assert not list(tmp_path.rglob("*.log"))


@pytest.mark.parametrize("missing", [("second",), ("second", "third")])
def test_api_skips_missing_fallback_keys_and_retains_actionable_error(tmp_path, monkeypatch, missing):
    calls = []

    def transport(**kw):
        calls.append(kw["model"])
        if kw["model"] == "first":
            raise transient()
        assert kw["model"] == "third"
        return response("third")

    cfg, store, coordinator = setup(tmp_path, monkeypatch, transport)
    for name in missing:
        del coordinator.agent_env[f"{name.upper()}_KEY"]
    monkeypatch.setattr("time.sleep", lambda delay: None)
    row = coordinator.run_job("demo", "j", "task")[0]
    assert "second" not in calls
    for name in missing:
        assert any(a["outcome"] == "fallback" and "ApiKeyMissing" in a["detail"]
                   and f"export {name.upper()}_KEY" in a["detail"]
                   for a in store.attempt_log("j", "implement"))
    if "third" in missing:
        assert row.status == "blocked" and row.error_code == "ApiKeyMissing"
        assert "export THIRD_KEY" in row.error
        assert "third" not in calls
    else:
        assert row.status == "completed", row.error
        assert (row.configured_profile, row.profile, row.model) == ("first", "third", "third")


@pytest.mark.parametrize("recover_primary", [False, True])
def test_api_profile_identity_uses_selected_endpoint_for_shared_model(tmp_path, monkeypatch, recover_primary):
    calls = []
    primary_failed = False

    def transport(**kw):
        nonlocal primary_failed
        calls.append(kw["api_base"])
        if kw["api_base"] == "https://first.example/v1" and not primary_failed:
            raise transient()
        assert kw["api_key"] == ("fixture-key-first" if primary_failed else "fixture-key-second")
        primary_failed = True
        return response("first")

    cfg, store, coordinator = setup(tmp_path, monkeypatch, transport)
    cfg.profiles["first"].base_url = "https://first.example/v1"
    cfg.profiles["second"].base_url = "https://second.example/v1"
    cfg.profiles["second"].model = cfg.profiles["first"].model
    monkeypatch.setattr("time.sleep", lambda delay: None)
    if recover_primary:
        original_run = ApiConversation.run

        def run_twice(self):
            original_run(self)
            original_run(self)

        monkeypatch.setattr(ApiConversation, "run", run_twice)
    row = coordinator.run_job("demo", "j", "task")[0]
    assert row.status == "completed", row.error
    expected = "first" if recover_primary else "second"
    assert (row.configured_profile, row.profile, row.model) == ("first", expected, "first")
    assert calls[-1] == f"https://{expected}.example/v1"
    assert "https://second.example/v1" in calls
    assert "APIConnectionError" in row.fallback_reason
    store.close()
    assert StateStore(cfg.state_db).stages("j")[0].profile == expected


@pytest.mark.parametrize("error", [RuntimeError("unknown candidate"), BudgetExceededError(current_cost=2, max_budget=1)])
def test_api_unknown_candidate_or_budget_stops_without_calling_next(tmp_path, monkeypatch, error):
    calls = []
    def transport(**kw):
        calls.append(kw["model"])
        if kw["model"] == "first":
            raise transient()
        if kw["model"] == "second":
            raise error
        pytest.fail("must not call third after an unknown failure or exhausted budget")
    cfg, store, coordinator = setup(tmp_path, monkeypatch, transport)
    monkeypatch.setattr("time.sleep", lambda delay: None)
    row = coordinator.run_job("demo", "j", "task")[0]
    assert row.status == "blocked" and "third" not in calls


@pytest.mark.parametrize("actual", [None, "author", "substituted"])
def test_api_review_requires_response_model_evidence(tmp_path, monkeypatch, actual):
    def transport(**kw):
        return response(actual)
    cfg, store, coordinator = setup(tmp_path, monkeypatch, transport)
    store.seed_job("j", "demo", "task", [{"stage": "implement", "role": "implement", "profile": "first"}])
    from oh_factory.errors import StageBlocked
    with pytest.raises(StageBlocked) as error:
        coordinator.execute_stage("demo", "j", "implement", "review", tmp_path,
                                  independent_from=["author"], require_independent=True)
    assert error.value.code in ("ModelConflict", "ModelMismatch")
    assert store.stages("j")[0].model == actual


def test_keyless_sdk_profiles_never_contain_runtime_keys(tmp_path):
    from oh_factory.config import ApiProfile
    from tempfile import TemporaryDirectory
    first = ApiProfile(kind="api", model="openai/first", api_key_env="FIRST")
    second = ApiProfile(kind="api", model="openai/second", api_key_env="SECOND")
    executor = ApiExecutor("first", first, env={"FIRST": "fixture-secret-one", "SECOND": "fixture-secret-two"})
    executor.fallback_profiles = {"second": second}
    with TemporaryDirectory(dir=tmp_path) as directory:
        executor.profile_store_dir = directory
        agent = executor.build_agent(None)
        files = list(Path(directory).rglob("*.json"))
        assert files
        assert all("fixture-secret" not in path.read_text() for path in files)
        assert "fixture-secret" not in agent.model_dump_json()


def test_api_fallback_preserves_independence_and_skips_author_candidate(tmp_path, monkeypatch):
    calls = []
    def transport(**kw):
        calls.append(kw["model"])
        if kw["model"] == "first":
            raise transient()
        assert kw["model"] == "third"
        return response("third")
    cfg, store, coordinator = setup(tmp_path, monkeypatch, transport)
    monkeypatch.setattr("time.sleep", lambda delay: None)
    store.seed_job("j", "demo", "task", [{"stage": "implement", "role": "implement", "profile": "first"}])
    row = coordinator.execute_stage("demo", "j", "implement", "review", tmp_path,
                                    independent_from=["second"], require_independent=True)
    assert row.status == "completed" and row.profile == "third"
    assert "second" not in calls and json.loads(row.models) == ["third"]


def test_api_missing_auxiliary_callback_invalidates_evidence(tmp_path):
    from types import SimpleNamespace
    from oh_factory.executors import _metadata
    from openhands.sdk.llm.utils.metrics import Metrics
    metrics = Metrics(model_name="requested")
    metrics.add_response_latency(1, "first")
    metrics.add_response_latency(1, "auxiliary-without-callback")
    conversation = SimpleNamespace(agent=None, conversation_stats=SimpleNamespace(get_combined_metrics=lambda: metrics))
    metadata = _metadata(conversation, ["verified-first-response"])
    assert metadata["models"] == ["verified-first-response", None]


def test_api_registry_callback_covers_auxiliary_and_new_sessions(tmp_path):
    from openhands.sdk import LLM
    from openhands.sdk.llm.llm_registry import LLMRegistry
    from oh_factory.config import ApiProfile
    executor = ApiExecutor("role", ApiProfile(kind="api", model="openai/requested"), env={})
    registry = LLMRegistry()
    registry.set_log_completions_callback(executor.record_response)
    for name in ("primary", "condenser", "new-subagent"):
        llm = LLM(model="openai/requested", api_key=None, usage_id=name, log_completions_to_file=True)
        registry.add(llm)
        registry.sessions[name].telemetry.log_llm_call(response(f"actual-{name}"), cost=None)
    assert executor.response_models == ["actual-primary", "actual-condenser", "actual-new-subagent"]
