import io
import urllib.error

from scripts import chatgpt_send
from src.session_ops.chatgpt_direct_client import SessionOpsError
from src.session_ops.mcp_server import _ERROR_MESSAGES, _RETRYABLE, _exception_code


class _Opener:
    def __init__(self, errors):
        self.errors = list(errors)
        self.seen = []

    def open(self, request, timeout):
        error = self.errors.pop(0)
        self.seen.append(error)
        raise error


def _http_error(status, body, headers=None):
    return urllib.error.HTTPError(
        "https://chatgpt.com/backend-api/sentinel/chat-requirements",
        status,
        "upstream failure",
        headers or {},
        io.BytesIO(body),
    )


def _api(opener):
    api = chatgpt_send.ChatGPTAPI.__new__(chatgpt_send.ChatGPTAPI)
    api.account = "acct3"
    api.is_anon = False
    api.cookie = ""
    api.token = "test-token"
    api._opener = opener
    api.last_headers = {}
    api.last_body = ""
    api.last_status = 0
    api.last_truncated = False
    api.last_partial_path = None
    api.last_partial_bytes = 0
    api.quota = {}
    return api


def test_real_http_error_401_token_revoked_is_auth_failure_and_closed():
    error = _http_error(401, b'{"error":"token_revoked"}')
    api = _api(_Opener([error]))
    status, body = api.req("GET", "https://chatgpt.com/backend-api/sentinel/chat-requirements")

    assert status == 401
    assert api.last_status == 401
    assert body == '{"error":"token_revoked"}'
    assert chatgpt_send.ChatGPTAPI.classify_failure(status, body) == "auth"
    assert error.fp is None or error.fp.closed


def test_real_http_error_429_preserves_retry_after_and_rate_limit_classification():
    error = _http_error(429, b'{"error":"rate_limited"}', {"Retry-After": "17"})
    api = _api(_Opener([error]))
    status, body = api.req("GET", "https://chatgpt.com/backend-api/sentinel/chat-requirements")

    assert status == 429
    assert api.last_status == 429
    assert api.last_headers == {"retry-after": "17"}
    assert api._retry_after(30, body) == 17
    assert chatgpt_send.ChatGPTAPI.classify_failure(status, body) == "ratelimit"
    assert error.fp is None or error.fp.closed


def test_real_http_error_429_then_401_has_no_cross_attempt_status_or_header_leak():
    rate_limit = _http_error(429, b'{"error":"rate_limited"}', {"Retry-After": "23"})
    revoked = _http_error(401, b'{"error":"token_revoked"}')
    opener = _Opener([rate_limit, revoked])
    api = _api(opener)

    first_status, first_body = api.req("GET", "https://chatgpt.com/backend-api/sentinel/chat-requirements")
    first_backoff = api._retry_after(30, first_body)
    second_status, second_body = api.req("GET", "https://chatgpt.com/backend-api/sentinel/chat-requirements")

    assert (first_status, first_backoff) == (429, 23)
    assert second_status == 401
    assert api.last_status == 401
    assert api.last_headers == {}
    assert api.quota == {}
    assert api.last_body == second_body
    assert chatgpt_send.ChatGPTAPI.classify_failure(second_status, second_body) == "auth"
    assert all(error.fp is None or error.fp.closed for error in opener.seen)


def test_network_and_non_auth_http_errors_are_not_token_revoked():
    class NetworkFailure:
        def open(self, request, timeout):
            raise urllib.error.URLError("connection reset")

    network_api = _api(NetworkFailure())
    status, body = network_api.req("GET", "https://chatgpt.com/backend-api/sentinel/chat-requirements")
    assert status == 0
    assert network_api.last_status == 0
    assert chatgpt_send.ChatGPTAPI.classify_failure(status, body) == "proxy"

    forbidden = _http_error(403, b"forbidden")
    other_api = _api(_Opener([forbidden]))
    status, body = other_api.req("GET", "https://chatgpt.com/backend-api/sentinel/chat-requirements")
    assert status == 403
    assert chatgpt_send.ChatGPTAPI.classify_failure(status, body) == "other"
    assert forbidden.fp is None or forbidden.fp.closed


def test_service_unavailable_is_preserved_by_mcp_exception_mapping():
    error = SessionOpsError(
        "SERVICE_UNAVAILABLE",
        "another SO MCP process already owns this ChatGPT queue database",
    )
    code, details = _exception_code(error)
    assert code == "SERVICE_UNAVAILABLE"
    assert details["detail"]
    assert code in _ERROR_MESSAGES
    assert _RETRYABLE[code] is True
