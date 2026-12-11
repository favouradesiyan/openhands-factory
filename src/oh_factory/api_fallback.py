"""Public SDK adapters for runtime credentials and response-model attestation.

The SDK owns API retry/fallback ordering and budget handling. Disk profiles are keyless.
"""
from contextvars import ContextVar

from openhands.sdk.llm import FallbackStrategy
from pydantic import Field, SecretStr

from .errors import StageBlocked


# SDK fallback calls share primary telemetry, which cannot identify the endpoint.
selected_api_profile: ContextVar[tuple[str, str] | None] = ContextVar("selected_api_profile", default=None)


class RuntimeFallbackStrategy(FallbackStrategy):
    # Public try_fallback/call_fn boundary: no SDK private state is replaced.
    runtime: dict = Field(exclude=True, repr=False)

    def try_fallback(self, primary_model, primary_error, primary_metrics, call_fn, *, primary=None):
        fatal = None
        unavailable = None

        def call(candidate):
            nonlocal fatal, unavailable
            if fatal is not None:
                # SDK 1.67 catches unknown errors. Prevent further provider calls,
                # then rethrow the original error when SDK iteration returns.
                raise fatal
            name, profile, env, observe = self.runtime[(candidate.model, candidate.base_url)]
            key = env.get(profile.api_key_env) if profile.api_key_env else None
            if profile.api_key_env and not key:
                unavailable = StageBlocked(f"{name}: export {profile.api_key_env} before retrying", "ApiKeyMissing")
                observe(name, unavailable)
                raise unavailable
            candidate = candidate.model_copy(update={"api_key": SecretStr(key) if key else None})
            observe(name, primary_error)
            token = selected_api_profile.set((name, candidate.model))
            try:
                return call_fn(candidate)
            except Exception as exc:
                if not self.should_fallback(exc):
                    fatal = exc
                raise
            finally:
                selected_api_profile.reset(token)

        result = super().try_fallback(primary_model, primary_error, primary_metrics, call, primary=primary)
        if fatal is not None:
            raise fatal
        if result is None and unavailable is not None:
            raise unavailable
        return result
