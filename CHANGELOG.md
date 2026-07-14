# Changelog

All notable changes to `kicksite-mcp` are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.1.0] - 2026-07-14

### Added

- First MCP server for the Kicksite Public API.
- 25 tools across 11 Kicksite resources: students, prospects, memberships,
  recurring billings, invoices, classes, class sessions, attendance, belt
  promotions, programs, locations, staff, communications, and notes.
- OAuth 2 client_credentials authentication (school-level
  `subdomain + client_id + client_secret` from Kicksite
  `Settings > Integrations > Zapier`).
- Proactive bearer-token refresh 60s before expiry, `asyncio.Lock` to
  serialize concurrent refreshes, single 401-forced refresh + retry.
- Typed exception hierarchy (`KicksiteAuthError`, `KicksiteNotFoundError`,
  `KicksiteRateLimitError`, `KicksiteAPIError`, `KicksiteConnectionError`)
  with structured `http_status`, `error_code`, `request_id`, `retry_after`.
- HTTP status dispatch table — one row per status code, no `if/elif` chains.
- Application-level retry with exponential backoff + full jitter, honoring
  the `Retry-After` header on 429s. Transient 5xx retried up to 3x.
- isError-compliance per the Blackwell MCP security audit — tools re-raise
  exceptions so FastMCP sets `isError=true` on the wire response.
- JSONL audit logging per tool call (`audit.py`) — secret redaction, string
  truncation, fail-open sink, structured fields (ts, tool, args, result_size,
  is_error, error_type, duration_ms, request_id).
- Shared `httpx.AsyncClient` with connection pooling and transport-level
  retries.
- 50 tests via `respx` + `hypothesis` (property-based round-trip for
  `list_students`), 0% live API calls.
- `py.typed` marker (PEP 561) so downstream mypy picks up the types.
- ruff (full rule set) + mypy --strict + ruff-format clean.

### Security

- `KICKSITE_CLIENT_SECRET` and the `Authorization` header are auto-redacted
  in the JSONL audit trail.
- The fail-open audit sink falls back to stderr if the configured file path
  can't be opened — the tool never breaks because logging failed.
