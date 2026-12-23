import httpx
import pytest
from google.genai import errors as genai_errors

from app.services.error_mapping import (
    ERROR_USER_MESSAGES,
    classify_dispatched_provider_error,
    classify_provider_error,
    describe_provider_error,
)


def _status_error(code: int, body: str = "") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://example.com/")
    response = httpx.Response(code, content=body.encode(), request=request)
    return httpx.HTTPStatusError(message=f"HTTP {code}", request=request, response=response)


def test_all_error_codes_have_messages():
    expected_codes = {
        "INVALID_KEY", "PROVIDER_RATE_LIMITED", "CONTENT_POLICY", "TIMEOUT",
        "NETWORK", "EMPTY_RESPONSE", "PROVIDER_CLIENT_ERROR", "PROVIDER_SERVER_ERROR",
    }
    assert expected_codes.issubset(ERROR_USER_MESSAGES.keys())


def test_timeout_exception():
    exc = httpx.TimeoutException("timed out")
    code, msg = classify_provider_error(exc)
    assert code == "TIMEOUT"
    assert msg == ERROR_USER_MESSAGES["TIMEOUT"]


def test_connect_error_is_network():
    exc = httpx.ConnectError("connection refused")
    code, _ = classify_provider_error(exc)
    assert code == "NETWORK"


def test_401_is_invalid_key():
    code, _ = classify_provider_error(_status_error(401))
    assert code == "INVALID_KEY"


def test_429_is_provider_rate_limited():
    code, _ = classify_provider_error(_status_error(429))
    assert code == "PROVIDER_RATE_LIMITED"


@pytest.mark.parametrize(
    ("status", "error_code"),
    [(400, "insufficient_quota"), (403, "credit_balance_exhausted"), (400, "project_spend_limit_exceeded")],
)
def test_openai_quota_errors_are_provider_rate_limits(status, error_code):
    code, message = classify_provider_error(
        _status_error(status, '{"error":{"code":"' + error_code + '"}}')
    )
    assert code == "PROVIDER_RATE_LIMITED"
    assert "Agent Allowance" in message


def test_openai_quota_error_type_without_code_is_provider_rate_limit():
    code, _ = classify_provider_error(
        _status_error(400, '{"error":{"type":"insufficient_quota","code":null}}')
    )
    assert code == "PROVIDER_RATE_LIMITED"


def test_openai_billing_error_after_dispatch_requires_confirmation():
    code, message, provider_rate_limited = classify_dispatched_provider_error(
        _status_error(400, '{"error":{"code":"billing_hard_limit_reached"}}'), "openai"
    )
    assert code == "PROVIDER_OUTCOME_UNKNOWN"
    assert provider_rate_limited and "may have been charged" in message


def test_400_with_policy_body_is_content_policy():
    code, _ = classify_provider_error(_status_error(400, '{"error": "content policy violation"}'))
    assert code == "CONTENT_POLICY"


def test_400_without_policy_keyword_is_client_error():
    code, _ = classify_provider_error(_status_error(400, '{"error": "invalid parameter"}'))
    assert code == "PROVIDER_CLIENT_ERROR"


def test_500_is_server_error():
    code, _ = classify_provider_error(_status_error(500))
    assert code == "PROVIDER_SERVER_ERROR"


def test_unknown_exception_falls_back_to_server_error():
    code, _ = classify_provider_error(RuntimeError("who knows"))
    assert code == "PROVIDER_SERVER_ERROR"


def _gemini_error(code: int, status: str, message: str) -> genai_errors.APIError:
    payload = {"error": {"code": code, "status": status, "message": message}}
    cls = genai_errors.ClientError if code < 500 else genai_errors.ServerError
    return cls(code, payload)


@pytest.mark.parametrize(
    ("code", "status", "message", "expected"),
    [
        (400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key.", "INVALID_KEY"),
        (403, "PERMISSION_DENIED", "Method doesn't allow unregistered callers.", "INVALID_KEY"),
        (429, "RESOURCE_EXHAUSTED", "You exceeded your current quota.", "PROVIDER_RATE_LIMITED"),
        (400, "INVALID_ARGUMENT", "Request blocked by safety filters.", "CONTENT_POLICY"),
        (400, "FAILED_PRECONDITION", "User location is not supported for the API use.", "PROVIDER_CLIENT_ERROR"),
        (404, "NOT_FOUND", "models/x is not found for API version v1beta.", "PROVIDER_CLIENT_ERROR"),
        (504, "DEADLINE_EXCEEDED", "Deadline expired before operation could complete.", "TIMEOUT"),
        (500, "INTERNAL", "An internal error has occurred.", "PROVIDER_SERVER_ERROR"),
        (503, "UNAVAILABLE", "The model is overloaded.", "PROVIDER_SERVER_ERROR"),
    ],
)
def test_gemini_sdk_errors_are_classified(code, status, message, expected):
    got, msg = classify_provider_error(_gemini_error(code, status, message))
    assert got == expected
    assert msg == ERROR_USER_MESSAGES[expected]


def test_gemini_error_detail_is_logged_not_shown():
    exc = _gemini_error(429, "RESOURCE_EXHAUSTED", "quota for gemini-3-pro-image is 0")
    _, msg = classify_provider_error(exc)
    assert "gemini-3-pro" not in msg
    described = describe_provider_error(exc)
    assert "429" in described and "RESOURCE_EXHAUSTED" in described and "quota" in described


def test_messages_never_leak_exception_detail():
    exc = _status_error(500, "this should not leak to users")
    _, msg = classify_provider_error(exc)
    assert "this should not leak" not in msg
