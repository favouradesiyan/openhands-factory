"""Narrow ACP failure classification; task outcomes never enter this path.

Patterns are source-derived, not live captures. See docs/fallback-sdk-prerequisites.md.
"""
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


def acp_failure(exc, label, *, in_turn=False):
    if isinstance(exc, ProviderFailure):
        return exc
    if isinstance(exc, RequestError):
        data = exc.data if isinstance(exc.data, dict) else {}
        info = data.get("codexErrorInfo", data.get("codex_error_info"))
        kind = data.get("errorKind")
        message = data.get("message") or str(exc) or ""
        if info == "usageLimitExceeded" or (isinstance(message, str) and message.startswith(CLAUDE_LIMIT_PREFIXES)):
            return ProviderFailure(f"{label}: provider usage limit reached", "UsageLimit",
                                   sdk_retried=in_turn and exc.code == -32603)
        if info in ("rateLimitExceeded", "serverOverloaded", "internalServerError", "flexUnavailable") \
                or kind in ("rate_limit", "overloaded_error"):
            return ProviderFailure(f"{label}: provider unavailable ({info or kind})", "ProviderUnavailable",
                                   transient=True, sdk_retried=in_turn and exc.code == -32603)
        # Codex ACP v2.2.2 generated CodexErrorInfo variants, not free-form HTTP text.
        if isinstance(info, dict):
            for variant in ("httpConnectionFailed", "responseStreamConnectionFailed",
                            "responseStreamDisconnected", "responseTooManyFailedAttempts"):
                detail = info.get(variant)
                if not isinstance(detail, dict):
                    continue
                status = detail.get("httpStatusCode")
                if status is None or status == 429 or (type(status) is int and 500 <= status < 600):
                    return ProviderFailure(f"{label}: {variant} (HTTP {status})", "ProviderUnavailable",
                                           transient=True, sdk_retried=in_turn and exc.code == -32603)
        if kind in ("transport_lost", "worker_shutdown"):
            return ProviderFailure(f"{label}: {kind}", "ProviderUnavailable", transient=True,
                                   sdk_retried=in_turn and exc.code == -32603)
    if isinstance(exc, (ConnectionError, EOFError)):
        return ProviderFailure(f"{label}: provider connection lost", "ProviderUnavailable",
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
