"""Credential-free raw SDK contracts for issue #16.

The strict xfail records an upstream catch-all behavior. Product tests cover
RuntimeFallbackStrategy's public-boundary guard against that behavior.
See docs/fallback-sdk-prerequisites.md for the integration and remaining gaps.
"""

import json

import pytest
from litellm import ModelResponse
from litellm.exceptions import APIConnectionError, BudgetExceededError, RateLimitError
from openhands.sdk import LLM
from openhands.sdk.llm import FallbackStrategy
from openhands.sdk.llm.llm_profile_store import LLMProfileStore

from oh_factory.errors import StageBlocked


@pytest.fixture
def strategy(tmp_path):
    store = LLMProfileStore(tmp_path / "profiles")
    for name in ("first", "second"):
        store.save(name, LLM(model=f"openai/{name}", api_key=None))
    return FallbackStrategy(fallback_llms=["first", "second"],
                            profile_store_dir=store.base_dir)


def transient():
    return APIConnectionError(message="fixture connection failure",
                              llm_provider="openai", model="primary")


def try_fallback(strategy, call):
    primary = LLM(model="openai/primary", api_key=None, usage_id="factory-test-role")
    return strategy.try_fallback(primary.model, transient(), primary.metrics,
                                 call, primary=primary)


@pytest.mark.parametrize("error,eligible", [
    (transient(), True),
    (RateLimitError(message="fixture 429", llm_provider="openai", model="primary"), True),
    (BudgetExceededError(current_cost=2, max_budget=1), False),
    (RuntimeError("unrecognized failure"), False),
    (StageBlocked("rejected review", "ReviewRejected"), False),
    (StageBlocked("failed check", "CheckFailed"), False),
    (StageBlocked("repair limit", "RepairBudgetExhausted"), False),
])
def test_sdk_primary_failure_eligibility(strategy, error, eligible):
    assert strategy.should_fallback(error) is eligible


def test_sdk_tries_api_candidates_in_order(strategy):
    calls = []
    response = object()

    def call(llm):
        calls.append(llm.model)
        assert llm.usage_id == "factory-test-role"
        assert llm.fallback_strategy is None
        if len(calls) == 1:
            raise transient()
        return response

    assert try_fallback(strategy, call) is response
    assert calls == ["openai/first", "openai/second"]


def test_sdk_candidate_budget_exhaustion_stops_fallback(strategy):
    calls = []

    def call(llm):
        calls.append(llm.model)
        raise BudgetExceededError(current_cost=2, max_budget=1)

    with pytest.raises(BudgetExceededError):
        try_fallback(strategy, call)
    assert calls == ["openai/first"]


@pytest.mark.xfail(strict=True, raises=pytest.fail.Exception,
                   reason="SDK 1.67 swallows unknown candidate errors; #16 must fail closed")
def test_sdk_unknown_candidate_error_must_stop_fallback(strategy):
    calls = []

    def call(llm):
        calls.append(llm.model)
        if len(calls) == 1:
            raise RuntimeError("unrecognized candidate failure")
        return object()

    with pytest.raises(RuntimeError, match="unrecognized candidate failure"):
        try_fallback(strategy, call)
    assert calls == ["openai/first"]


def test_public_completion_callback_contains_response_model(tmp_path):
    llm = LLM(model="openai/requested", api_key=None, log_completions_to_file=True,
              log_completions_folder=str(tmp_path / "logs"))
    seen = []
    llm.telemetry.set_log_completions_callback(
        lambda filename, data: seen.append(json.loads(data)))
    llm.telemetry.log_llm_call(ModelResponse(model="actual-response-model"), cost=None)

    assert len(seen) == 1
    assert seen[0]["response"]["model"] == "actual-response-model"
    assert llm.model == "openai/requested"
    assert not list(tmp_path.iterdir())


def test_public_completion_callback_failure_does_not_supply_identity():
    llm = LLM(model="openai/requested", api_key=None, log_completions_to_file=True)
    calls = []

    def broken_callback(filename, data):
        calls.append(filename)
        raise ValueError("fixture cannot record response identity")

    llm.telemetry.set_log_completions_callback(broken_callback)
    # Logging failures are swallowed by the SDK. A coordinator must require
    # affirmative response evidence rather than substituting llm.model.
    with pytest.warns(UserWarning, match="Telemetry logging failed"):
        llm.telemetry.log_llm_call(ModelResponse(model="actual-response-model"), cost=None)
    assert len(calls) == 1
