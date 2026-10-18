from enum import StrEnum


class ErrorCode(StrEnum):
    UNAUTHORIZED = "UNAUTHORIZED"
    INVALID_REQUEST = "INVALID_REQUEST"
    IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    DOCUMENT_NOT_FOUND = "DOCUMENT_NOT_FOUND"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    # Run failure codes (stored in agent_runs.error_code)
    RESEARCH_FAILED = "RESEARCH_FAILED"
    TIMEOUT = "TIMEOUT"
    ORPHANED = "ORPHANED"
    SHUTDOWN = "SHUTDOWN"


class RFError(Exception):
    """An error with a stable code that the API maps to an HTTP response."""

    def __init__(self, status_code: int, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
