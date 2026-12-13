"""Narrow ACP failure classification; task outcomes never enter this path.

Patterns are source-derived, not live captures. See docs/fallback-sdk-prerequisites.md.
"""
import math

from acp.exceptions import RequestError

from .errors import StageBlocked

# @anthropic-ai/claude-agent-sdk 0.3.312 USAGE_LIMIT_ERROR_PREFIXES.
CLAUDE_LIMIT_PREFIXES = (
    "You've hit your", "You've reached your", "You're out of usage credits",
    "Your org is out of usage · add funds to continue",
    "Your org is out of usage · contact your admin",
    "Your seat type doesn't include usage credits", "Your seat type doesn't include usage",
    "Your usage allocation has been disabled by your admin",
    "Your group's usage limit is set to $0", "Fable 5 requires usage credits",
    "You're out of extra usage", "Your seat type doesn't include extra usage",
)


class ProviderFailure(StageBlocked):
    def __init__(self, message, code, *, transient=False, sdk_retried=False,
                 reset_at=None, retry_after=None):
        super().__init__(message, code)
        self.transient, self.sdk_retried = transient, sdk_retried
        self.reset_at, self.retry_after = reset_at, retry_after


PROVIDER_REASONS = {"UsageLimit": "provider usage limit reached",
                    "ProviderUnavailable": "provider unavailable"}


def timing(value):
    if type(value) not in (float, int) or value < 0:
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def safe_failure(exc, label):
    code = exc.code
    if (type(code) is not str or code not in (*PROVIDER_REASONS, "TransientError")
            or type(exc.transient) is not bool or type(exc.sdk_retried) is not bool):
        return StageBlocked(f"{label}: unclassified provider failure", "Blocked")
    message = PROVIDER_REASONS.get(code, "transient provider failure")
    return ProviderFailure(f"{label}: {message}", code, transient=exc.transient,
                           sdk_retried=exc.sdk_retried, reset_at=timing(exc.reset_at),
                           retry_after=timing(exc.retry_after))


def acp_failure(exc, label, *, in_turn=False):
    if isinstance(exc, ProviderFailure):
        return safe_failure(exc, label)
    if isinstance(exc, RequestError):
        retried = getattr(exc, "sdk_retried", False) is True or (in_turn and exc.code == -32603)
        data = exc.data if isinstance(exc.data, dict) else {}
        info = data.get("codexErrorInfo", data.get("codex_error_info"))
        kind = data.get("errorKind")
        message = data.get("message") or str(exc) or ""
        if info == "usageLimitExceeded" or (isinstance(message, str) and message.startswith(CLAUDE_LIMIT_PREFIXES)):
            return ProviderFailure(f"{label}: provider usage limit reached", "UsageLimit",
                                   sdk_retried=retried)
        if info in ("rateLimitExceeded", "serverOverloaded", "internalServerError", "flexUnavailable") \
                or kind in ("rate_limit", "overloaded_error"):
            return ProviderFailure(f"{label}: provider unavailable", "ProviderUnavailable",
                                   transient=True, sdk_retried=retried)
        # Codex ACP v2.2.2 generated CodexErrorInfo variants, not free-form HTTP text.
        if isinstance(info, dict):
            for variant in ("httpConnectionFailed", "responseStreamConnectionFailed",
                            "responseStreamDisconnected", "responseTooManyFailedAttempts"):
                detail = info.get(variant)
                if not isinstance(detail, dict):
                    continue
                status = detail.get("httpStatusCode")
                if status is None or status == 429 or (type(status) is int and 500 <= status < 600):
                    return ProviderFailure(f"{label}: provider unavailable", "ProviderUnavailable",
                                           transient=True, sdk_retried=retried)
        if kind in ("transport_lost", "worker_shutdown"):
            return ProviderFailure(f"{label}: provider unavailable", "ProviderUnavailable", transient=True,
                                   sdk_retried=retried)
    if isinstance(exc, (ConnectionError, EOFError)):
        return ProviderFailure(f"{label}: provider unavailable", "ProviderUnavailable",
                               transient=True, sdk_retried=in_turn)
    return None


def conflicts(model, forbidden, *, api=False):
    if not model:
        return True
    if not api:
        return model in forbidden
    return any(other and model.split("/", 1)[-1] == other.split("/", 1)[-1] for other in forbidden)


FALLBACK_CODES = {"ACPAuthRequired", "ApiKeyMissing", "ACPSpawnError", "ACPStartupTimeout",
                  "ACPTimeout"}
