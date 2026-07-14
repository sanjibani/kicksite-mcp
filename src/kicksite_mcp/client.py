"""Async HTTP client for Kicksite.

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling and transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.
- **Proactive OAuth 2 token refresh** with ``asyncio.Lock`` and a 60-second
  pre-expiry buffer (per authlib best practice).

Auth model (per Kicksite's "Integrations > Zapier" setup card in the school
web UI):

- KICKSITE_SUBDOMAIN: the school subdomain (e.g. ``dragonkarate`` for
  ``https://dragonkarate.kicksite.net``).
- KICKSITE_CLIENT_ID: OAuth 2 client_id, issued per-school.
- KICKSITE_CLIENT_SECRET: OAuth 2 client_secret, shown once at issuance.

Kicksite exposes two hosts: ``auth.kicksite.net`` for token issuance and
``api.kicksite.net`` for the multi-tenant REST API. The bearer token is
school-scoped via the client_id/client_secret pair, so the API base URL
does NOT need the subdomain baked in.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from typing import Any, cast
from urllib.parse import urlencode

import httpx
import structlog

from . import __version__
from .exceptions import (
    KicksiteAPIError,
    KicksiteAuthError,
    KicksiteConnectionError,
    KicksiteError,
    KicksiteNotFoundError,
    KicksiteRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_AUTH_URL = "https://auth.kicksite.net"
DEFAULT_BASE_URL = "https://api.kicksite.net"
API_PATH_PREFIX = "/api/v1"
DEFAULT_TIMEOUT = 30.0

# Connection pool sizing — httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

# Token refresh: refresh 60s before expiry so requests mid-flight don't
# hit a stale-token 401. Kicksite's tokens are short-lived (typically 1h).
TOKEN_REFRESH_BUFFER_SECONDS = 60.0

# Pagination defaults
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --- HTTP status → exception dispatch ---------------------------------------
#
# Single source of truth for "given an HTTP status code, which typed exception
# do we raise?". Each entry is (matcher, ExceptionClass, message_builder).
# Adding a new status code = one row, no new if/elif branches.

from collections.abc import Callable  # noqa: E402  (top-down readability)


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
        or response.headers.get("x-correlation-id")
        or response.headers.get("x-kicksite-request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 sec 7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"Kicksite resource not found: {r.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"Kicksite rejected the request (HTTP {r.status_code}). "
        "Check KICKSITE_SUBDOMAIN, KICKSITE_CLIENT_ID, and KICKSITE_CLIENT_SECRET. "
        "Re-create the integration in Kicksite > Settings > Integrations > Zapier "
        "if the secret was lost."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "Kicksite rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"Kicksite server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[
        Callable[[int], bool],
        type[KicksiteError],
        Callable[[httpx.Response], str],
    ]
] = [
    (lambda c: c == 404, KicksiteNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), KicksiteAuthError, _msg_auth),
    (lambda c: c == 429, KicksiteRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, KicksiteAPIError, _msg_server_error),
]


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


class KicksiteClient:
    """Async client for Kicksite's REST API.

    Auth: OAuth 2 client_credentials issued per-school via
    Kicksite > Settings > Integrations > Zapier. The client proactively
    refreshes the access token 60 seconds before expiry and serializes
    refreshes with an ``asyncio.Lock`` so concurrent callers do not stampede
    the auth server.
    """

    def __init__(
        self,
        *,
        subdomain: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        auth_url: str = DEFAULT_AUTH_URL,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        subdomain = subdomain or os.environ.get("KICKSITE_SUBDOMAIN")
        client_id = client_id or os.environ.get("KICKSITE_CLIENT_ID")
        client_secret = client_secret or os.environ.get("KICKSITE_CLIENT_SECRET")

        if not subdomain:
            raise KicksiteAuthError(
                "Kicksite subdomain missing. Set KICKSITE_SUBDOMAIN "
                "(the bit before '.kicksite.net' in your school URL)."
            )
        if not client_id or not client_secret:
            raise KicksiteAuthError(
                "Kicksite OAuth credentials missing. Set KICKSITE_CLIENT_ID and "
                "KICKSITE_CLIENT_SECRET. Create them in Kicksite > Settings > "
                "Integrations > Zapier."
            )

        assert subdomain is not None
        assert client_id is not None
        assert client_secret is not None
        self._subdomain: str = subdomain
        self._client_id: str = client_id
        self._client_secret: str = client_secret
        self._auth_url = auth_url.rstrip("/")
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        # OAuth 2 token cache (populated lazily on first request)
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"kicksite_mcp/{__version__}",
                "Accept": "application/json",
            },
            follow_redirects=False,
        )

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> KicksiteClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- OAuth 2 token management ---------------------------------------------

    async def _ensure_fresh_token(self) -> str:
        """Return a non-expired access token, refreshing if needed.

        Uses ``asyncio.Lock`` to serialize refreshes so N concurrent callers
        all share the same freshly-minted token (per authlib best practice).
        """
        cutoff = time.monotonic() + TOKEN_REFRESH_BUFFER_SECONDS
        if self._access_token is not None and self._token_expires_at > cutoff:
            return self._access_token

        async with self._token_lock:
            # Re-check under the lock — another coroutine may have refreshed
            # while we were waiting.
            cutoff = time.monotonic() + TOKEN_REFRESH_BUFFER_SECONDS
            if self._access_token is not None and self._token_expires_at > cutoff:
                return self._access_token
            await self._refresh_token()
            assert self._access_token is not None
            return self._access_token

    async def _refresh_token(self) -> None:
        """Exchange client_credentials for a fresh access token.

        The Kicksite auth server returns ``{access_token, token_type, expires_in}``
        on success. We store ``expires_at = monotonic + expires_in`` so the
        expiry check survives clock jumps.
        """
        url = f"{self._auth_url}/oauth/token"
        log.info("token.refresh.start", auth_url=url, subdomain=self._subdomain)
        t0 = time.monotonic()
        try:
            response = await self._client.post(
                url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "scope": "public",  # Kicksite's public-school scope
                },
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            duration_ms = (time.monotonic() - t0) * 1000
            log.error(
                "token.refresh.connection_error",
                error=str(exc),
                duration_ms=round(duration_ms, 1),
            )
            raise KicksiteConnectionError(
                f"Network failure refreshing Kicksite OAuth token: {exc}",
            ) from exc

        duration_ms = (time.monotonic() - t0) * 1000
        log.info(
            "token.refresh.end",
            status=response.status_code,
            duration_ms=round(duration_ms, 1),
        )

        if response.status_code != 200:
            error_code = "unknown"
            with contextlib.suppress(Exception):
                body = response.json()
                if isinstance(body, dict):
                    error_code = str(body.get("error", body.get("error_description", "unknown")))
            log.error(
                "token.refresh.rejected",
                status=response.status_code,
                error_code=error_code,
            )
            # OAuth 2 spec error codes map cleanly to typed exceptions.
            if error_code in {"invalid_client", "invalid_client_credentials"}:
                raise KicksiteAuthError(
                    f"Kicksite rejected the client credentials ({error_code}). "
                    "Re-create the integration in Kicksite > Settings > Integrations > Zapier "
                    "and copy the new client_id / client_secret pair.",
                    http_status=response.status_code,
                    error_code=error_code,
                ) from None
            if error_code in {"invalid_scope", "insufficient_scope"}:
                raise KicksiteAuthError(
                    f"Kicksite rejected the requested scope ({error_code}). "
                    "Verify the integration has the 'public' scope enabled.",
                    http_status=response.status_code,
                    error_code=error_code,
                ) from None
            raise KicksiteAuthError(
                f"Kicksite token refresh failed (HTTP {response.status_code}, error={error_code}).",
                http_status=response.status_code,
                error_code=error_code,
            )

        data = response.json()
        token = data.get("access_token")
        if not token:
            log.error("token.refresh.no_token_in_response")
            raise KicksiteAuthError(
                "Kicksite token response missing 'access_token' field.",
                http_status=200,
            )
        self._access_token = str(token)
        expires_in = float(data.get("expires_in", 3600))
        self._token_expires_at = time.monotonic() + expires_in
        log.info(
            "token.refresh.success",
            expires_in=expires_in,
            token_type=data.get("token_type", "Bearer"),
        )

    # --- Request execution ----------------------------------------------------

    def _build_url(
        self,
        path: str,
        params: dict[str, Any] | None,
    ) -> str:
        """Compose full URL with regular params."""
        if not params:
            return f"{API_PATH_PREFIX}{path}"
        clean = {k: str(v) for k, v in params.items() if v is not None}
        query = urlencode(clean, doseq=True)
        return f"{API_PATH_PREFIX}{path}?{query}" if query else f"{API_PATH_PREFIX}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Issue an authenticated request with retry on transient errors.

        On a 401 we force-refresh the token once and retry; persistent 401s
        surface as ``KicksiteAuthError``.
        """
        url_path = self._build_url(path, params)
        last_exc: KicksiteError | None = None
        attempted_refresh = False

        for attempt in range(self._max_retries + 1):
            token = await self._ensure_fresh_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if json is not None:
                headers["Content-Type"] = "application/json"

            log.info("request.start", method=method, path=url_path, attempt=attempt)
            t0 = time.monotonic()
            try:
                response = await self._client.request(
                    method,
                    url_path,
                    json=json,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                duration_ms = (time.monotonic() - t0) * 1000
                log.warning(
                    "request.connection_error",
                    method=method,
                    path=url_path,
                    error=str(exc),
                    duration_ms=round(duration_ms, 1),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise KicksiteConnectionError(
                    f"Network failure calling Kicksite {method} {url_path}: {exc}",
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "request.end",
                method=method,
                path=url_path,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            # 401 with a "we already retried this" budget = surface it.
            if response.status_code == 401 and not attempted_refresh:
                attempted_refresh = True
                log.warning("request.token_expired_forcing_refresh")
                async with self._token_lock:
                    self._access_token = None
                    self._token_expires_at = 0.0
                # retry immediately, no backoff
                continue

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                log.warning(
                    "request.retry",
                    method=method,
                    path=url_path,
                    status=response.status_code,
                    attempt=attempt,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

            if 200 <= response.status_code < 300:
                text = response.text
                if not text:
                    return None
                try:
                    return response.json()
                except ValueError:
                    return text

            try:
                self._raise_for_status(response)
            except KicksiteRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (KicksiteAPIError, KicksiteAuthError, KicksiteNotFoundError):
                raise
            except KicksiteError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception.

        Uses the ``_STATUS_DISPATCH`` table (defined at module level). Adding
        a new status code = one row, no new branches.
        """
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is KicksiteRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        # Fallback for any 3xx or other non-2xx we haven't classified.
        raise KicksiteAPIError(
            f"Kicksite returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ----- Pagination helper --------------------------------------------------

    async def _iter_pages(
        self,
        method: str,
        path: str,
        *,
        base_params: dict[str, Any] | None = None,
        page_size_param: str = "per_page",
        page_param: str = "page",
        items_key: str | None = None,
    ) -> Any:
        """Auto-paginate an endpoint that returns a list (sync generator).

        ``items_key`` is the JSON top-level key holding the array
        (e.g. ``"students"``, ``"prospects"``). If the response is a bare
        list, pass ``items_key=None``.

        Yields one record at a time, transparently walking pages until the
        server signals it returned a short page.
        """
        params = dict(base_params or {})
        requested_size = int(params.get(page_size_param, DEFAULT_PAGE_SIZE))
        params[page_size_param] = max(1, min(MAX_PAGE_SIZE, requested_size))
        page_no = int(params.get(page_param, 1))

        while True:
            params[page_param] = page_no
            payload = await self._request(method, path, params=params)
            if items_key is None:
                items = payload if isinstance(payload, list) else []
            else:
                items = payload.get(items_key, []) if isinstance(payload, dict) else []
            if not items:
                return
            for item in items:
                yield item
            if len(items) < params[page_size_param]:
                return
            page_no += 1

    # ----- Health ------------------------------------------------------------

    async def health_check(self) -> dict[str, Any]:
        """Confirm auth works and return a small status payload.

        Calls ``GET /api/v1/schools/current`` which returns the authenticated
        school's profile. If we get a 200, the OAuth 2 flow is working.
        """
        return cast("dict[str, Any]", await self._request("GET", "/schools/current"))

    # ----- Students (active members / enrolled students) ---------------------

    async def list_students(
        self,
        *,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
        status: str | None = None,
        location_id: int | None = None,
        program_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """List active students (paged)."""
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "status": status,
            "location_id": location_id,
            "program_id": program_id,
        }
        payload = await self._request("GET", "/students", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("students", []))
        return []

    async def iter_students(
        self,
        *,
        status: str | None = None,
        location_id: int | None = None,
        program_id: int | None = None,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> Any:
        """Auto-paginate through every student."""
        base: dict[str, Any] = {
            "status": status,
            "location_id": location_id,
            "program_id": program_id,
            "per_page": per_page,
        }
        async for s in self._iter_pages(
            "GET",
            "/students",
            base_params=base,
            items_key="students",
        ):
            yield s

    async def get_student(self, student_id: int) -> dict[str, Any]:
        """Fetch a single student by id."""
        return cast(
            "dict[str, Any]",
            await self._request("GET", f"/students/{int(student_id)}"),
        )

    async def search_students(
        self,
        query: str,
        *,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """Search students by name / email / phone.

        Kicksite's ``/students/search`` endpoint matches a free-text query
        across student name, email, phone, and member number.
        """
        payload = await self._request(
            "GET",
            "/students/search",
            params={"q": query, "per_page": per_page},
        )
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("students", []))
        return []

    async def create_student(
        self,
        *,
        first_name: str,
        last_name: str,
        email: str | None = None,
        phone: str | None = None,
        program_id: int | None = None,
        location_id: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a new active student (skipping the prospect/trial funnel).

        For the standard lead-to-student conversion, prefer
        ``create_prospect`` + the Kicksite UI to graduate the trial; this
        method exists for back-fills and imports.
        """
        body: dict[str, Any] = {
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
            "program_id": program_id,
            "location_id": location_id,
        }
        if extra:
            body.update(extra)
        return cast(
            "dict[str, Any]",
            await self._request("POST", "/students", json=body),
        )

    async def update_student_status(
        self,
        student_id: int,
        status: str,
    ) -> dict[str, Any]:
        """Change a student's status (Active / Frozen / Inactive)."""
        valid = {"Active", "Frozen", "Inactive"}
        if status not in valid:
            raise ValueError(f"status must be one of {sorted(valid)}, got {status!r}")
        return cast(
            "dict[str, Any]",
            await self._request(
                "PATCH",
                f"/students/{int(student_id)}",
                json={"status": status},
            ),
        )

    # ----- Prospects (leads: Lead / Appointments / Trial / Archived) ---------

    async def list_prospects(
        self,
        *,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
        status: str | None = None,
        location_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """List prospects (leads in the trial funnel)."""
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "status": status,
            "location_id": location_id,
        }
        payload = await self._request("GET", "/prospects", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("prospects", []))
        return []

    async def iter_prospects(
        self,
        *,
        status: str | None = None,
        location_id: int | None = None,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> Any:
        """Auto-paginate through every prospect."""
        base: dict[str, Any] = {
            "status": status,
            "location_id": location_id,
            "per_page": per_page,
        }
        async for p in self._iter_pages(
            "GET",
            "/prospects",
            base_params=base,
            items_key="prospects",
        ):
            yield p

    async def get_prospect(self, prospect_id: int) -> dict[str, Any]:
        """Fetch a single prospect by id."""
        return cast(
            "dict[str, Any]",
            await self._request("GET", f"/prospects/{int(prospect_id)}"),
        )

    async def search_prospects(
        self,
        query: str,
        *,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """Search prospects by name / email / phone."""
        payload = await self._request(
            "GET",
            "/prospects/search",
            params={"q": query, "per_page": per_page},
        )
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("prospects", []))
        return []

    async def create_prospect(
        self,
        *,
        first_name: str,
        last_name: str,
        email: str | None = None,
        phone: str | None = None,
        prospect_source: str | None = None,
        location_id: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a new prospect (lead)."""
        body: dict[str, Any] = {
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
            "prospect_source": prospect_source,
            "location_id": location_id,
        }
        if extra:
            body.update(extra)
        return cast(
            "dict[str, Any]",
            await self._request("POST", "/prospects", json=body),
        )

    # ----- Memberships -------------------------------------------------------

    async def list_memberships(
        self,
        *,
        student_id: int | None = None,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """List memberships. Filter by student_id to see one student's memberships."""
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "student_id": student_id,
        }
        payload = await self._request("GET", "/memberships", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("memberships", []))
        return []

    async def get_membership(self, membership_id: int) -> dict[str, Any]:
        """Fetch a single membership by id."""
        return cast(
            "dict[str, Any]",
            await self._request("GET", f"/memberships/{int(membership_id)}"),
        )

    # ----- Recurring billings (EFT / credit-card autopay) --------------------

    async def list_recurring_billings(
        self,
        *,
        student_id: int | None = None,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """List recurring billings. Filter by student_id to see one student's autopay."""
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "student_id": student_id,
        }
        payload = await self._request("GET", "/recurring_billings", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast(
                "list[dict[str, Any]]",
                payload.get("recurring_billings", payload.get("billings", [])),
            )
        return []

    # ----- Invoices (one-time charges) ---------------------------------------

    async def list_invoices(
        self,
        *,
        student_id: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """List invoices (one-time charges).

        Dates are ISO-8601 (``YYYY-MM-DD``). Filter by student_id to see one
        student's invoices.
        """
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "student_id": student_id,
            "start_date": start_date,
            "end_date": end_date,
        }
        payload = await self._request("GET", "/invoices", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("invoices", []))
        return []

    # ----- Classes, class sessions, attendance -------------------------------

    async def list_classes(
        self,
        *,
        program_id: int | None = None,
        location_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """List class definitions (the recurring class schedule)."""
        params: dict[str, Any] = {
            "program_id": program_id,
            "location_id": location_id,
        }
        payload = await self._request("GET", "/classes", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("classes", []))
        return []

    async def list_class_sessions(
        self,
        *,
        class_id: int | None = None,
        location_id: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """List scheduled class sessions in a date range."""
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "class_id": class_id,
            "location_id": location_id,
            "start_date": start_date,
            "end_date": end_date,
        }
        payload = await self._request("GET", "/class_sessions", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast(
                "list[dict[str, Any]]",
                payload.get("class_sessions", payload.get("sessions", [])),
            )
        return []

    async def list_attendance(
        self,
        *,
        class_session_id: int | None = None,
        student_id: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """List attendance records, filterable by class session, student, or date range."""
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "class_session_id": class_session_id,
            "student_id": student_id,
            "start_date": start_date,
            "end_date": end_date,
        }
        payload = await self._request("GET", "/attendance", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("attendance", []))
        return []

    async def record_attendance(
        self,
        *,
        student_id: int,
        class_session_id: int,
        status: str = "present",
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Record an attendance entry for a student at a class session.

        ``status`` is one of ``present``, ``absent``, ``late``, ``excused``.
        """
        body: dict[str, Any] = {
            "student_id": student_id,
            "class_session_id": class_session_id,
            "status": status,
        }
        if notes is not None:
            body["notes"] = notes
        return cast(
            "dict[str, Any]",
            await self._request("POST", "/attendance", json=body),
        )

    # ----- Belt promotions (martial-arts-specific) --------------------------

    async def list_belt_promotions(
        self,
        *,
        student_id: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """List belt-promotion history (martial-arts-specific feature).

        Each record captures a student advancing from one belt/rank to
        another, including test date, test score, and instructor.
        """
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "student_id": student_id,
            "start_date": start_date,
            "end_date": end_date,
        }
        payload = await self._request("GET", "/belt_promotions", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast(
                "list[dict[str, Any]]",
                payload.get("belt_promotions", payload.get("promotions", [])),
            )
        return []

    async def create_belt_promotion(
        self,
        *,
        student_id: int,
        from_rank: str,
        to_rank: str,
        promotion_date: str,
        instructor_id: int | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Record a belt promotion (rank advancement) for a student."""
        body: dict[str, Any] = {
            "student_id": student_id,
            "from_rank": from_rank,
            "to_rank": to_rank,
            "promotion_date": promotion_date,
        }
        if instructor_id is not None:
            body["instructor_id"] = instructor_id
        if notes is not None:
            body["notes"] = notes
        return cast(
            "dict[str, Any]",
            await self._request("POST", "/belt_promotions", json=body),
        )

    # ----- Programs, locations, staff ---------------------------------------

    async def list_programs(self) -> list[dict[str, Any]]:
        """List program definitions (e.g. Little Dragons, Adult Karate)."""
        payload = await self._request("GET", "/programs")
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("programs", []))
        return []

    async def list_locations(self) -> list[dict[str, Any]]:
        """List school branch locations."""
        payload = await self._request("GET", "/locations")
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("locations", []))
        return []

    async def list_staff(
        self,
        *,
        location_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """List school staff (instructors, admins, front-desk)."""
        params: dict[str, Any] = {"location_id": location_id}
        payload = await self._request("GET", "/staff", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("staff", []))
        return []

    # ----- Communications, notes ---------------------------------------------

    async def list_communications(
        self,
        *,
        student_id: int | None = None,
        prospect_id: int | None = None,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """List logged communications (email, SMS, call notes)."""
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "student_id": student_id,
            "prospect_id": prospect_id,
        }
        payload = await self._request("GET", "/communications", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast(
                "list[dict[str, Any]]",
                payload.get("communications", []),
            )
        return []

    async def send_communication(
        self,
        *,
        student_id: int | None = None,
        prospect_id: int | None = None,
        channel: str,
        subject: str,
        body: str,
    ) -> dict[str, Any]:
        """Log a communication (email / SMS) sent to a student or prospect.

        ``channel`` is one of ``email``, ``sms``. The body is stored as the
        message body; for SMS, Kicksite's gateway will deliver it if the
        account has SMS credits.
        """
        if channel not in {"email", "sms"}:
            raise ValueError(f"channel must be 'email' or 'sms', got {channel!r}")
        if not (student_id or prospect_id):
            raise ValueError("send_communication requires student_id or prospect_id")
        if student_id and prospect_id:
            raise ValueError("send_communication accepts student_id XOR prospect_id, not both")
        payload_body: dict[str, Any] = {
            "channel": channel,
            "subject": subject,
            "body": body,
            "student_id": student_id,
            "prospect_id": prospect_id,
        }
        return cast(
            "dict[str, Any]",
            await self._request("POST", "/communications", json=payload_body),
        )

    async def list_notes(
        self,
        *,
        student_id: int | None = None,
        prospect_id: int | None = None,
        page: int = 1,
        per_page: int = DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """List internal notes (free-text follow-up annotations)."""
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "student_id": student_id,
            "prospect_id": prospect_id,
        }
        payload = await self._request("GET", "/notes", params=params)
        if isinstance(payload, list):
            return cast("list[dict[str, Any]]", payload)
        if isinstance(payload, dict):
            return cast("list[dict[str, Any]]", payload.get("notes", []))
        return []

    async def create_note(
        self,
        *,
        body: str,
        student_id: int | None = None,
        prospect_id: int | None = None,
    ) -> dict[str, Any]:
        """Create an internal note (follow-up annotation) on a student or prospect."""
        if not (student_id or prospect_id):
            raise ValueError("create_note requires student_id or prospect_id")
        if student_id and prospect_id:
            raise ValueError("create_note accepts student_id XOR prospect_id, not both")
        payload_body: dict[str, Any] = {
            "body": body,
            "student_id": student_id,
            "prospect_id": prospect_id,
        }
        return cast(
            "dict[str, Any]",
            await self._request("POST", "/notes", json=payload_body),
        )
