AUTH_ERRORS = ("ApiKeyMissing", "ApiAuthRequired", "ACPAuthRequired")


class FactoryError(Exception):
    """Base class for operator-facing errors."""


class ConfigError(FactoryError):
    """The configuration file is invalid."""


class StageBlocked(FactoryError):
    """A stage cannot run until the operator acts. The message says how."""

    def __init__(self, message: str, code: str = "Blocked"):
        super().__init__(message)
        self.code = code


class StateReconciliationError(FactoryError):
    """State could not be adopted; callers must not write a stage/run outcome."""
