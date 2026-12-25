"""Errors raised by the service layer.

Each carries a stable ``code`` and a user-facing ``message``. Transports map
the class to their own status: REST uses ``status_code``; MCP can use ``code``.
"""


class ServiceError(Exception):
    status_code = 500

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        # Extra machine-readable fields returned beside code and message.
        self.details = details or {}


class ValidationError(ServiceError):
    status_code = 400


class NotFoundError(ServiceError):
    status_code = 404


class ConflictError(ServiceError):
    status_code = 409


class UpstreamError(ServiceError):
    """A provider or storage dependency failed; retrying may help."""

    status_code = 502


class InternalError(ServiceError):
    status_code = 500


def brand_not_found() -> NotFoundError:
    return NotFoundError("BRAND_NOT_FOUND", "Brand not found")


class ForbiddenError(ServiceError):
    status_code = 403


class Unavailable(Exception):
    """Clerk verification is temporarily unavailable."""


class RateLimited(ValidationError):
    def __init__(self, seconds):
        super().__init__(
            "RATE_LIMITED", "Agent Allowance reached. Wait before retrying."
        )
        self.retry_after_seconds = seconds
