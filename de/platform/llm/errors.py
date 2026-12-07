"""LLM error classes (DESIGN §11.1). Task-level vs infrastructure-level matters (§5.10)."""


class LLMError(Exception):
    error_class = "unknown"
    retriable = False
    infra = False

    def __init__(self, message: str = "", retry_after: float | None = None, dependency: str | None = None):
        super().__init__(message or self.error_class)
        self.retry_after = retry_after
        self.dependency = dependency


class RateLimited(LLMError):
    error_class, retriable = "rate_limited", True


class Overloaded(LLMError):
    error_class, retriable = "overloaded", True


class ServerError(LLMError):
    error_class, retriable = "server_error", True


class Timeout(LLMError):
    error_class, retriable = "timeout", True


class ConnectionFailed(LLMError):
    error_class, retriable = "connection", True


class IncompleteStream(LLMError):
    """Stream ended without a final marker: partial output is discarded (§11.1)."""
    error_class, retriable = "incomplete_stream", True


class ContextTooLong(LLMError):
    error_class = "context_too_long"


class InvalidRequest(LLMError):
    error_class = "invalid_request"


class AuthError(LLMError):
    error_class, infra = "auth", True


class QuotaExhausted(LLMError):
    error_class, infra = "quota", True


class InfraUnavailable(LLMError):
    """Raised to the runtime: dependency is down with no fallback -> WAITING(infra)."""
    error_class, infra = "infra_unavailable", True


FAULT_KINDS = {
    "rate_limited": RateLimited,
    "overloaded": Overloaded,
    "server_error": ServerError,
    "timeout": Timeout,
    "connection": ConnectionFailed,
    "incomplete_stream": IncompleteStream,
    "auth": AuthError,
}
