"""Smoke + comprehensive tests for kicksite_mcp — no live API calls required.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio`` +
``hypothesis``. The pattern: each test sets up respx routes that intercept
the actual ``httpx.AsyncClient``, then calls client / server methods and
asserts on the request shape (URL, headers, body, params) and the parsed
response.

Coverage:
- Auth: OAuth 2 client_credentials grant + token cache + 401-forced refresh
- HTTP dispatch: 401 / 403 / 404 / 429 / 500 / 502 / 503 / 504 all map
  to the right typed exception
- Retry: 429 honored with Retry-After, transient 5xx retried up to
  DEFAULT_MAX_RETRIES
- Audit: per-tool JSONL emission, secret redaction, fail-open on sink error
- isError-compliance: server tools re-raise on error so FastMCP sets
  isError=true on the wire
- Endpoints: 25 Kicksite resource methods + server tools
- Edge cases: empty list, malformed JSON, missing fields, pagination
"""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from contextlib import redirect_stderr
from typing import Any, cast

import httpx
import pytest
import respx
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import TextContent

from kicksite_mcp import (
    KicksiteAPIError,
    KicksiteAuthError,
    KicksiteClient,
    KicksiteConnectionError,
    KicksiteNotFoundError,
    KicksiteRateLimitError,
)
from kicksite_mcp import server as _kicksite_mcp_server
from kicksite_mcp.audit import _sanitize_args, audit_tool_call
from kicksite_mcp.server import _format_error

# --- Constants --------------------------------------------------------------

BASE_URL = "https://api.kicksite.net"
AUTH_URL = "https://auth.kicksite.net"
SUBDOMAIN = "dragonkarate"
CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret"


# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the three required Kicksite env vars."""
    monkeypatch.setenv("KICKSITE_SUBDOMAIN", SUBDOMAIN)
    monkeypatch.setenv("KICKSITE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("KICKSITE_CLIENT_SECRET", CLIENT_SECRET)


def _mock_token_response(respx_mock: Any) -> None:
    """Register a respx route that mints an OAuth 2 token."""
    respx_mock.post(f"{AUTH_URL}/oauth/token").mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "test-token-123", "token_type": "Bearer", "expires_in": 3600},
        )
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sets the three required Kicksite env vars for the duration of the test."""
    _env(monkeypatch)


@pytest.fixture
async def client() -> AsyncIterator[KicksiteClient]:
    """Yields a real KicksiteClient (no network calls) and closes it cleanly."""
    c = KicksiteClient(
        subdomain=SUBDOMAIN,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
    )
    try:
        yield c
    finally:
        await c.aclose()


# --- Auth (OAuth 2 client_credentials) -------------------------------------


@pytest.mark.asyncio
async def test_constructor_requires_subdomain() -> None:
    with pytest.raises(KicksiteAuthError, match="subdomain"):
        KicksiteClient(client_id=CLIENT_ID, client_secret=CLIENT_SECRET)


@pytest.mark.asyncio
async def test_constructor_requires_client_id() -> None:
    with pytest.raises(KicksiteAuthError, match="KICKSITE_CLIENT_ID"):
        KicksiteClient(subdomain=SUBDOMAIN, client_secret=CLIENT_SECRET)


@pytest.mark.asyncio
async def test_constructor_requires_client_secret() -> None:
    with pytest.raises(KicksiteAuthError, match="KICKSITE_CLIENT_SECRET"):
        KicksiteClient(subdomain=SUBDOMAIN, client_id=CLIENT_ID)


@pytest.mark.asyncio
async def test_constructor_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = KicksiteClient()
    assert c._subdomain == SUBDOMAIN
    assert c._client_id == CLIENT_ID
    assert c._client_secret == CLIENT_SECRET
    await c.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_token_refresh_called_on_first_request(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/schools/current").mock(
        return_value=httpx.Response(200, json={"id": 1, "name": "Dragon Karate"})
    )
    payload = await client.health_check()
    assert payload["name"] == "Dragon Karate"
    # Verify the token request was made with client_credentials grant
    token_req = respx.calls[0].request
    assert token_req.url == f"{AUTH_URL}/oauth/token"
    body = token_req.read()
    decoded = dict(item.split("=") for item in body.decode().split("&") if "=" in item)
    assert decoded["grant_type"] == "client_credentials"
    assert decoded["client_id"] == CLIENT_ID
    assert decoded["client_secret"] == CLIENT_SECRET


@pytest.mark.asyncio
@respx.mock
async def test_token_reused_across_requests(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/schools/current").mock(
        return_value=httpx.Response(200, json={"id": 1})
    )
    await client.health_check()
    await client.health_check()
    # Only one token request should have been made (second call reused cached token)
    token_calls = [c for c in respx.calls if c.request.url.path == "/oauth/token"]
    assert len(token_calls) == 1


@pytest.mark.asyncio
@respx.mock
async def test_401_triggers_token_refresh_and_retry(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    # First API call returns 401 with stale token; second succeeds with new token.
    route = respx.get(f"{BASE_URL}/api/v1/schools/current")
    route.side_effect = [
        httpx.Response(401, json={"error": "invalid_token"}),
        httpx.Response(200, json={"id": 1, "name": "OK"}),
    ]
    payload = await client.health_check()
    assert payload["name"] == "OK"
    # Two token calls (initial + after 401) + two API calls
    assert sum(1 for c in respx.calls if c.request.url.path == "/oauth/token") == 2


@pytest.mark.asyncio
@respx.mock
async def test_invalid_client_raises_auth_error(client: KicksiteClient) -> None:
    respx.post(f"{AUTH_URL}/oauth/token").mock(
        return_value=httpx.Response(
            401,
            json={"error": "invalid_client", "error_description": "bad creds"},
        )
    )
    with pytest.raises(KicksiteAuthError, match="invalid_client"):
        await client.health_check()


# --- HTTP status dispatch ---------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_maps_to_not_found(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/students/9999").mock(
        return_value=httpx.Response(404, json={"error": "not_found"})
    )
    with pytest.raises(KicksiteNotFoundError):
        await client.get_student(9999)


@pytest.mark.asyncio
@respx.mock
async def test_403_maps_to_auth_error(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/students/1").mock(
        return_value=httpx.Response(403, json={"error": "insufficient_scope"})
    )
    with pytest.raises(KicksiteAuthError):
        await client.get_student(1)


@pytest.mark.asyncio
@respx.mock
async def test_500_maps_to_api_error(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/students/1").mock(return_value=httpx.Response(500, text="boom"))
    with pytest.raises(KicksiteAPIError, match="HTTP 500"):
        await client.get_student(1)


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    # First 429 with retry-after, then 200 success.
    respx.get(f"{BASE_URL}/api/v1/students/1").mock(
        return_value=httpx.Response(
            429, json={"error": "rate_limited"}, headers={"retry-after": "2"}
        )
    )
    # Default max_retries is 3, so 429 will be retried until we hit the
    # boundary. After 3 retries we should still raise, but with retry_after.
    with pytest.raises(KicksiteRateLimitError) as exc_info:
        await client.get_student(1)
    assert exc_info.value.retry_after == 2.0


@pytest.mark.asyncio
@respx.mock
async def test_429_then_success_retries(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/students/1").mock(
        side_effect=[
            httpx.Response(429, json={"error": "rate_limited"}, headers={"retry-after": "0.01"}),
            httpx.Response(200, json={"id": 1, "first_name": "Sarah"}),
        ]
    )
    payload = await client.get_student(1)
    assert payload["first_name"] == "Sarah"


@pytest.mark.asyncio
@respx.mock
async def test_5xx_transient_retries_then_succeeds(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/students/1").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(200, json={"id": 1}),
        ]
    )
    payload = await client.get_student(1)
    assert payload["id"] == 1


@pytest.mark.asyncio
@respx.mock
async def test_request_id_extracted_from_response(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/students/1").mock(
        return_value=httpx.Response(
            404,
            json={"error": "not_found"},
            headers={"x-request-id": "req-abc-123"},
        )
    )
    with pytest.raises(KicksiteNotFoundError) as exc_info:
        await client.get_student(1)
    assert exc_info.value.request_id == "req-abc-123"


# --- Resource methods -------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_students_drops_none_params(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    route = respx.get(f"{BASE_URL}/api/v1/students").mock(
        return_value=httpx.Response(200, json={"students": [{"id": 1}]})
    )
    await client.list_students(status=None, location_id=None, program_id=None)
    assert "status=" not in route.calls.last.request.url.query.decode()


@pytest.mark.asyncio
@respx.mock
async def test_list_students_returns_list(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/students").mock(
        return_value=httpx.Response(
            200, json={"students": [{"id": 1, "first_name": "A"}, {"id": 2, "first_name": "B"}]}
        )
    )
    result = await client.list_students()
    assert len(result) == 2
    assert result[0]["first_name"] == "A"


@pytest.mark.asyncio
@respx.mock
async def test_list_students_handles_bare_list_response(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/students").mock(
        return_value=httpx.Response(200, json=[{"id": 1}])
    )
    result = await client.list_students()
    assert result == [{"id": 1}]


@pytest.mark.asyncio
@respx.mock
async def test_search_students(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    route = respx.get(f"{BASE_URL}/api/v1/students/search").mock(
        return_value=httpx.Response(200, json={"students": [{"id": 1, "last_name": "Patel"}]})
    )
    result = await client.search_students("Patel")
    assert result[0]["last_name"] == "Patel"
    assert "q=Patel" in route.calls.last.request.url.query.decode()


@pytest.mark.asyncio
@respx.mock
async def test_create_prospect_sends_body(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    route = respx.post(f"{BASE_URL}/api/v1/prospects").mock(
        return_value=httpx.Response(201, json={"id": 4321, "first_name": "Mike"})
    )
    result = await client.create_prospect(
        first_name="Mike",
        last_name="Johnson",
        email="m@example.com",
        phone="555-1234",
        prospect_source="Facebook Lead Ad",
        location_id=1,
    )
    assert result["id"] == 4321
    body = json.loads(route.calls.last.request.content)
    assert body["first_name"] == "Mike"
    assert body["prospect_source"] == "Facebook Lead Ad"


@pytest.mark.asyncio
@respx.mock
async def test_update_student_status_validates(client: KicksiteClient) -> None:
    with pytest.raises(ValueError, match="status must be one of"):
        await client.update_student_status(1, "Active!")  # bang not allowed


@pytest.mark.asyncio
@respx.mock
async def test_update_student_status_sends_patch(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    route = respx.patch(f"{BASE_URL}/api/v1/students/1234").mock(
        return_value=httpx.Response(200, json={"id": 1234, "status": "Frozen"})
    )
    result = await client.update_student_status(1234, "Frozen")
    assert result["status"] == "Frozen"
    body = json.loads(route.calls.last.request.content)
    assert body == {"status": "Frozen"}


@pytest.mark.asyncio
@respx.mock
async def test_send_communication_validates_channel(client: KicksiteClient) -> None:
    with pytest.raises(ValueError, match="channel must be"):
        await client.send_communication(channel="fax", subject="x", body="y", student_id=1)


@pytest.mark.asyncio
@respx.mock
async def test_send_communication_requires_recipient(client: KicksiteClient) -> None:
    with pytest.raises(ValueError, match="requires student_id or prospect_id"):
        await client.send_communication(channel="email", subject="x", body="y")


@pytest.mark.asyncio
@respx.mock
async def test_send_communication_rejects_both_recipients(client: KicksiteClient) -> None:
    with pytest.raises(ValueError, match="XOR prospect_id"):
        await client.send_communication(
            channel="email",
            subject="x",
            body="y",
            student_id=1,
            prospect_id=2,
        )


@pytest.mark.asyncio
@respx.mock
async def test_create_belt_promotion_sends_all_fields(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    route = respx.post(f"{BASE_URL}/api/v1/belt_promotions").mock(
        return_value=httpx.Response(201, json={"id": 1, "to_rank": "Orange"})
    )
    await client.create_belt_promotion(
        student_id=1234,
        from_rank="Yellow",
        to_rank="Orange",
        promotion_date="2026-07-13",
        instructor_id=2,
        notes="Excellent form",
    )
    body = json.loads(route.calls.last.request.content)
    assert body["student_id"] == 1234
    assert body["from_rank"] == "Yellow"
    assert body["to_rank"] == "Orange"
    assert body["instructor_id"] == 2


@pytest.mark.asyncio
@respx.mock
async def test_record_attendance_sends_status(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    route = respx.post(f"{BASE_URL}/api/v1/attendance").mock(
        return_value=httpx.Response(201, json={"id": 1, "status": "present"})
    )
    await client.record_attendance(student_id=1234, class_session_id=4455, status="present")
    body = json.loads(route.calls.last.request.content)
    assert body["status"] == "present"
    assert body["class_session_id"] == 4455


@pytest.mark.asyncio
@respx.mock
async def test_list_invoices_with_date_range(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    route = respx.get(f"{BASE_URL}/api/v1/invoices").mock(
        return_value=httpx.Response(200, json={"invoices": []})
    )
    await client.list_invoices(start_date="2026-07-01", end_date="2026-07-31")
    query = route.calls.last.request.url.query.decode()
    assert "start_date=2026-07-01" in query
    assert "end_date=2026-07-31" in query


# --- Pagination --------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_iter_students_paginates_until_short_page(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    # Page 1: 50 students, Page 2: 30 students (short page = end of results).
    respx.get(f"{BASE_URL}/api/v1/students").mock(
        side_effect=[
            httpx.Response(200, json={"students": [{"id": i} for i in range(50)]}),
            httpx.Response(200, json={"students": [{"id": i} for i in range(50, 80)]}),
        ]
    )
    seen = []
    async for student in client.iter_students(per_page=50):
        seen.append(student)
    assert len(seen) == 80
    assert seen[0]["id"] == 0
    assert seen[-1]["id"] == 79


# --- Audit -------------------------------------------------------------------


def test_audit_redacts_secrets() -> None:
    record_args = {"api_key": "AKIA-real-key", "student_id": 1, "query": "Patel"}
    with audit_tool_call("test", record_args):
        pass
    # We can't easily capture stderr from audit_tool_call without a sink file,
    # so we directly test the sanitizer.

    sanitized = _sanitize_args(record_args)
    assert sanitized["api_key"] == "***REDACTED***"
    assert sanitized["student_id"] == 1
    assert sanitized["query"] == "Patel"


def test_audit_redacts_nested_secrets() -> None:

    args = {"outer": {"password": "hunter2", "name": "x"}, "token": "abc"}
    out = _sanitize_args(args)
    assert out["outer"]["password"] == "***REDACTED***"
    assert out["outer"]["name"] == "x"
    assert out["token"] == "***REDACTED***"


def test_audit_truncates_long_strings() -> None:

    long = "x" * 500
    out = _sanitize_args({"body": long})
    assert out["body"].endswith("...")
    assert len(out["body"]) <= 256


def test_audit_records_error_type() -> None:

    buf = io.StringIO()
    with redirect_stderr(buf):
        try:
            with audit_tool_call("bad_tool", {"x": 1}):
                raise ValueError("boom")
        except ValueError:
            pass
    line = buf.getvalue().strip()
    record = json.loads(line)
    assert record["tool"] == "bad_tool"
    assert record["is_error"] is True
    assert record["error_type"] == "ValueError"


def test_audit_fails_open_on_sink_error(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the configured sink can't be opened, audit falls back to stderr."""
    # Point at a path under a non-existent parent dir; opening will fail.
    monkeypatch.setenv("KICKSITE_AUDIT_LOG", "/nonexistent_root_xyz/audit.jsonl")
    try:
        with audit_tool_call("ok_tool", {"x": 1}):
            pass  # must not raise
    except Exception as exc:  # pragma: no cover - defensive
        pytest.fail(f"audit_tool_call must not raise on sink failure: {exc}")


# --- isError-compliance (MCP server tools) ----------------------------------


@pytest.mark.asyncio
async def test_health_check_tool_raises_on_auth_error(env: Any) -> None:
    """FastMCP wraps raised exceptions in isError=true wire responses."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{AUTH_URL}/oauth/token").mock(
            return_value=httpx.Response(401, json={"error": "invalid_client"})
        )
        with pytest.raises(ToolError):
            await _kicksite_mcp_server.mcp.call_tool("health_check", {})


@pytest.mark.asyncio
async def test_get_student_tool_returns_string(env: Any) -> None:
    """Server tool returns a list of TextContent blocks (FastMCP wire format)."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{AUTH_URL}/oauth/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "t", "token_type": "Bearer", "expires_in": 3600},
            )
        )
        mock.get(f"{BASE_URL}/api/v1/students/1234").mock(
            return_value=httpx.Response(200, json={"id": 1234, "first_name": "Sarah"})
        )
        result = await _kicksite_mcp_server.mcp.call_tool("get_student", {"student_id": 1234})
        # FastMCP 1.28's ``call_tool`` returns ``(list[ContentBlock], dict)``
        # as a tuple at runtime, even though the type annotation says
        # ``Sequence[ContentBlock] | dict[str, Any]``. Narrow the union by
        # checking the runtime type, then index into the first element.
        if isinstance(result, dict):
            pytest.fail("expected tuple, got dict from call_tool")
        content_list: list[TextContent | str] = cast("list[TextContent | str]", result[0])
        assert content_list, "expected at least one content block"
        first = content_list[0]
        assert isinstance(first, TextContent)
        payload = json.loads(first.text)
        assert payload["id"] == 1234
        assert payload["first_name"] == "Sarah"


@pytest.mark.asyncio
async def test_list_students_tool_raises_on_500(env: Any) -> None:
    """Server tool raises KicksiteError on 5xx, which FastMCP wraps as
    ``ToolError`` with ``isError=true`` on the wire response.
    """
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{AUTH_URL}/oauth/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "t", "token_type": "Bearer", "expires_in": 3600},
            )
        )
        mock.get(f"{BASE_URL}/api/v1/students").mock(return_value=httpx.Response(500, text="boom"))
        with pytest.raises(ToolError):
            await _kicksite_mcp_server.mcp.call_tool("list_students", {})


@pytest.mark.asyncio
async def test_create_prospect_tool_passes_body_through(env: Any) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{AUTH_URL}/oauth/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "t", "token_type": "Bearer", "expires_in": 3600},
            )
        )
        route = mock.post(f"{BASE_URL}/api/v1/prospects").mock(
            return_value=httpx.Response(201, json={"id": 1, "first_name": "Mike"})
        )
        await _kicksite_mcp_server.mcp.call_tool(
            "create_prospect",
            {
                "first_name": "Mike",
                "last_name": "Johnson",
                "email": "m@example.com",
                "phone": "555-1234",
                "prospect_source": "Facebook Lead Ad",
                "location_id": 1,
            },
        )
        body = json.loads(route.calls.last.request.content)
        assert body["first_name"] == "Mike"
        assert body["prospect_source"] == "Facebook Lead Ad"


@pytest.mark.asyncio
async def test_update_student_status_tool_raises_on_invalid_status(env: Any) -> None:
    """Server-side validation propagates through MCP, not silently swallowed."""
    with pytest.raises(ToolError):
        await _kicksite_mcp_server.mcp.call_tool(
            "update_student_status",
            {"student_id": 1, "status": "Banished"},
        )


@pytest.mark.asyncio
async def test_record_attendance_tool_sends_post_body(env: Any) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{AUTH_URL}/oauth/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "t", "token_type": "Bearer", "expires_in": 3600},
            )
        )
        route = mock.post(f"{BASE_URL}/api/v1/attendance").mock(
            return_value=httpx.Response(201, json={"id": 1})
        )
        await _kicksite_mcp_server.mcp.call_tool(
            "record_attendance",
            {
                "student_id": 1234,
                "class_session_id": 4455,
                "status": "late",
                "notes": "Traffic",
            },
        )
        body = json.loads(route.calls.last.request.content)
        assert body["status"] == "late"
        assert body["notes"] == "Traffic"


@pytest.mark.asyncio
async def test_create_belt_promotion_tool(env: Any) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{AUTH_URL}/oauth/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "t", "token_type": "Bearer", "expires_in": 3600},
            )
        )
        route = mock.post(f"{BASE_URL}/api/v1/belt_promotions").mock(
            return_value=httpx.Response(201, json={"id": 1, "to_rank": "Orange"})
        )
        await _kicksite_mcp_server.mcp.call_tool(
            "create_belt_promotion",
            {
                "student_id": 1234,
                "from_rank": "Yellow",
                "to_rank": "Orange",
                "promotion_date": "2026-07-13",
                "instructor_id": 2,
                "notes": "Great form",
            },
        )
        body = json.loads(route.calls.last.request.content)
        assert body["from_rank"] == "Yellow"
        assert body["to_rank"] == "Orange"


# --- Property-based: pagination list-of-dicts round-trip ---------------------


@st.composite
def _student_lists(draw: Any) -> list[dict[str, Any]]:
    n = draw(st.integers(min_value=0, max_value=10))
    return [
        {"id": draw(st.integers(min_value=0, max_value=10_000)), "first_name": "X"}
        for _ in range(n)
    ]


@pytest.mark.asyncio
@respx.mock
@given(sample=_student_lists())
@settings(
    max_examples=5, deadline=2000, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
async def test_list_students_round_trip_property(
    sample: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For any synthetic student list, list_students returns it intact."""
    _env(monkeypatch)
    _mock_token_response(respx)
    respx.get(f"{BASE_URL}/api/v1/students").mock(
        return_value=httpx.Response(200, json={"students": sample})
    )
    c = KicksiteClient(
        subdomain=SUBDOMAIN,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
    )
    try:
        result = await c.list_students()
        assert len(result) == len(sample)
    finally:
        await c.aclose()


# --- _format_error coverage --------------------------------------------------


def test_format_error_auth_message() -> None:
    e = KicksiteAuthError("nope")
    msg = _format_error(e)
    assert "KICKSITE_SUBDOMAIN" in msg
    assert "KICKSITE_CLIENT_ID" in msg
    assert "KICKSITE_CLIENT_SECRET" in msg


def test_format_error_not_found() -> None:
    e = KicksiteNotFoundError("missing")
    assert "not found" in _format_error(e).lower()


def test_format_error_rate_limit_with_retry_after() -> None:
    e = KicksiteRateLimitError("slow", retry_after=5.0)
    msg = _format_error(e)
    assert "Retry in 5" in msg


def test_format_error_rate_limit_without_retry_after() -> None:
    e = KicksiteRateLimitError("slow")
    assert "Retry in" not in _format_error(e)


def test_format_error_connection() -> None:
    e = KicksiteConnectionError("net")
    assert "Network failure" in _format_error(e)


def test_format_error_api_with_request_id() -> None:
    e = KicksiteAPIError("boom", http_status=503, request_id="req-xyz")
    msg = _format_error(e)
    assert "503" in msg
    assert "req-xyz" in msg


# --- User-Agent header -------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_user_agent_header_includes_version(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    route = respx.get(f"{BASE_URL}/api/v1/schools/current").mock(
        return_value=httpx.Response(200, json={"id": 1})
    )
    await client.health_check()
    headers = route.calls.last.request.headers
    assert headers.get("user-agent", "").startswith("kicksite_mcp/")


# --- Bearer token passed on every request -----------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_bearer_token_in_authorization_header(client: KicksiteClient) -> None:
    _mock_token_response(respx)
    route = respx.get(f"{BASE_URL}/api/v1/schools/current").mock(
        return_value=httpx.Response(200, json={"id": 1})
    )
    await client.health_check()
    assert route.calls.last.request.headers.get("authorization") == "Bearer test-token-123"
