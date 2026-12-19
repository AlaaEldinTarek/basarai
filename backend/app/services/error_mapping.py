import httpx
from google.genai import errors as genai_errors

ERROR_USER_MESSAGES: dict[str, str] = {
    "INVALID_KEY":           "Your provider key was rejected. Please check your keys.",
    "RATE_LIMITED":          (
        "The provider is rate-limiting your account or its quota is used up. "
        "Try again in a moment, or check your provider plan and billing."
    ),
    "CONTENT_POLICY":        "The provider refused this prompt due to its content policy. Please try a different description.",
    "TIMEOUT":               "The request took too long to complete. Please try again.",
    "NETWORK":               "Could not reach the provider. Please check your connection and try again.",
    "EMPTY_RESPONSE":        "The provider returned no image. Please try again.",
    "PROVIDER_CLIENT_ERROR": "The provider rejected this request. Please try again or adjust your prompt.",
    "PROVIDER_SERVER_ERROR": "The provider service is temporarily unavailable. Please try again.",
}


_POLICY_WORDS = ("policy", "safety", "blocked")
_KEY_WORDS = ("api key", "api_key", "permission", "credential")


def _result(code: str) -> tuple[str, str]:
    return (code, ERROR_USER_MESSAGES[code])


def _classify_gemini_error(exc: genai_errors.APIError) -> tuple[str, str]:
    """Map a google-genai APIError (raised by the Gemini SDK, not httpx)."""
    status = exc.code or 0
    text = f"{exc.status or ''} {exc.message or ''}".lower()

    if status == 401 or "api key not valid" in text or "api_key_invalid" in text:
        return _result("INVALID_KEY")
    if status == 403:
        if any(word in text for word in _KEY_WORDS) or "permission_denied" in text:
            return _result("INVALID_KEY")
        return _result("PROVIDER_CLIENT_ERROR")
    if status == 429 or "resource_exhausted" in text:
        return _result("RATE_LIMITED")
    if status == 408 or "deadline_exceeded" in text:
        return _result("TIMEOUT")
    if 400 <= status < 500:
        if any(word in text for word in _POLICY_WORDS):
            return _result("CONTENT_POLICY")
        return _result("PROVIDER_CLIENT_ERROR")
    return _result("PROVIDER_SERVER_ERROR")


def describe_provider_error(exc: Exception) -> str:
    """Short, key-free description of a provider error for server logs."""
    if isinstance(exc, genai_errors.APIError):
        return f"gemini {exc.code} {exc.status}: {exc.message}"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"http {exc.response.status_code}: {exc.response.text[:500]}"
    return f"{type(exc).__name__}: {exc}"


def classify_provider_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, genai_errors.APIError):
        return _classify_gemini_error(exc)

    if isinstance(exc, httpx.TimeoutException):
        return ("TIMEOUT", ERROR_USER_MESSAGES["TIMEOUT"])

    if isinstance(exc, (httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)):
        return ("NETWORK", ERROR_USER_MESSAGES["NETWORK"])

    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 401:
            return ("INVALID_KEY", ERROR_USER_MESSAGES["INVALID_KEY"])
        if status == 403:
            body = exc.response.text.lower() if exc.response is not None else ""
            if (
                "api key" in body
                or "permission" in body
                or "credential" in body
            ):
                return ("INVALID_KEY", ERROR_USER_MESSAGES["INVALID_KEY"])
            return ("PROVIDER_CLIENT_ERROR", ERROR_USER_MESSAGES["PROVIDER_CLIENT_ERROR"])
        if status == 429:
            return ("RATE_LIMITED", ERROR_USER_MESSAGES["RATE_LIMITED"])
        if status in (400, 422):
            body = exc.response.text.lower() if exc.response is not None else ""
            if "policy" in body or "safety" in body or "blocked" in body:
                return ("CONTENT_POLICY", ERROR_USER_MESSAGES["CONTENT_POLICY"])
            return ("PROVIDER_CLIENT_ERROR", ERROR_USER_MESSAGES["PROVIDER_CLIENT_ERROR"])
        if 400 <= status < 500:
            return ("PROVIDER_CLIENT_ERROR", ERROR_USER_MESSAGES["PROVIDER_CLIENT_ERROR"])
        if 500 <= status < 600:
            return ("PROVIDER_SERVER_ERROR", ERROR_USER_MESSAGES["PROVIDER_SERVER_ERROR"])

    return ("PROVIDER_SERVER_ERROR", ERROR_USER_MESSAGES["PROVIDER_SERVER_ERROR"])
