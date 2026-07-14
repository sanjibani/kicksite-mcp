"""kicksite_mcp MCP server.

Exposes the Kicksite martial-arts-school management REST API as MCP tools so
Claude / Cursor / any MCP client can read and write dojo data.

Quick start::

    pip install -e .
    export KICKSITE_SUBDOMAIN=dragonkarate
    export KICKSITE_CLIENT_ID=<client_id from Kicksite Integrations>
    export KICKSITE_CLIENT_SECRET=<client_secret from Kicksite Integrations>
    kicksite_mcp

isError-compliance (Blackwell MCP security audit): every tool raises typed
exceptions on failure; FastMCP wraps them with ``isError=true`` on the wire
response. The old pattern of ``return _format_error(e)`` is NOT used - it
sets ``isError=false`` and leaves the agent unable to tell the tool failed.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import KicksiteClient
from .exceptions import (
    KicksiteAPIError,
    KicksiteAuthError,
    KicksiteConnectionError,
    KicksiteError,
    KicksiteNotFoundError,
    KicksiteRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any Kicksite error as a human-readable string.

    Used only as the message body for the re-raised exception (FastMCP
    does not use the return value when isError is true, but a clear
    message helps the agent self-correct).
    """
    if isinstance(e, KicksiteAuthError):
        return (
            "Authentication failed against Kicksite. "
            f"Check KICKSITE_SUBDOMAIN, KICKSITE_CLIENT_ID, and KICKSITE_CLIENT_SECRET. "
            "Re-create the integration in Kicksite > Settings > Integrations > Zapier "
            "if any of the three values changed. "
            f"Details: {e}"
        )
    if isinstance(e, KicksiteNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, KicksiteRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"Kicksite rate limit hit.{wait} Slow down."
    if isinstance(e, KicksiteConnectionError):
        return f"Network failure talking to Kicksite: {e}"
    if isinstance(e, KicksiteAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"Kicksite API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, KicksiteError):
        return f"Kicksite error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "kicksite_mcp",
    instructions=(
        "Tools for Kicksite — the management platform for martial arts schools "
        "(taekwondo, karate, jiu-jitsu, MMA, etc.). Read and write students, "
        "prospects, memberships, recurring billings, invoices, class sessions, "
        "attendance, belt promotions, communications, and notes. "
        "Auth via OAuth 2 client_credentials: set KICKSITE_SUBDOMAIN (the bit "
        "before '.kicksite.net' in your school URL), KICKSITE_CLIENT_ID, and "
        "KICKSITE_CLIENT_SECRET (both from Kicksite > Settings > Integrations > "
        "Zapier). The MCP proactively refreshes the bearer token 60s before "
        "expiry and retries 429s with exponential backoff honoring Retry-After."
    ),
)


def _client() -> KicksiteClient:
    return KicksiteClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Confirm credentials work and return the authenticated school profile.

    Use this first whenever the rest of the tools return auth errors - it
    surfaces the real problem in one round-trip.
    """
    with audit_tool_call("health_check", {}) as audit:
        try:
            payload = await _client().health_check()
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Students --------------------------------------------------------------


@mcp.tool()
async def list_students(
    page: int = 1,
    per_page: int = 50,
    status: str | None = None,
    location_id: int | None = None,
    program_id: int | None = None,
) -> str:
    """List active students at the school (paged).

    Use when: "show me my active students", "list students in the Adult
    Karate program", "who is enrolled at the Westside location?".

    Example: list_students(status="Active", program_id=3, per_page=100).

    status filter accepts "Active" / "Frozen" / "Inactive". Pass
    status=None to include all.
    """
    with audit_tool_call(
        "list_students",
        {
            "page": page,
            "per_page": per_page,
            "status": status,
            "location_id": location_id,
            "program_id": program_id,
        },
    ) as audit:
        try:
            payload = await _client().list_students(
                page=page,
                per_page=per_page,
                status=status,
                location_id=location_id,
                program_id=program_id,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"students": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def get_student(student_id: int) -> str:
    """Fetch one student by id.

    Use when: "show me the profile for student 1234", "get the belt rank
    and program for student 5678".

    Example: get_student(student_id=1234).
    """
    with audit_tool_call("get_student", {"student_id": student_id}) as audit:
        try:
            payload = await _client().get_student(student_id)
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


@mcp.tool()
async def search_students(query: str, per_page: int = 50) -> str:
    """Search students by free-text (name / email / phone / member number).

    Use when: "find all students named Patel", "look up student by phone
    555-1234", "find student by email sarah@...".

    Example: search_students(query="Patel").
    """
    with audit_tool_call(
        "search_students",
        {"query": query, "per_page": per_page},
    ) as audit:
        try:
            payload = await _client().search_students(query, per_page=per_page)
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"students": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def create_student(
    first_name: str,
    last_name: str,
    email: str | None = None,
    phone: str | None = None,
    program_id: int | None = None,
    location_id: int | None = None,
) -> str:
    """Create a new active student record (skipping the prospect/trial funnel).

    Use when: "import this student from a spreadsheet", "back-fill a record
    that was lost during a migration", or "promote a prospect to active
    student directly". For the standard lead-to-student path, prefer
    create_prospect and let the Kicksite UI graduate the trial.

    Example: create_student(first_name="Sarah", last_name="Patel",
    email="sarah@example.com", program_id=3, location_id=1).
    """
    with audit_tool_call(
        "create_student",
        {
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
            "program_id": program_id,
            "location_id": location_id,
        },
    ) as audit:
        try:
            payload = await _client().create_student(
                first_name=first_name,
                last_name=last_name,
                email=email,
                phone=phone,
                program_id=program_id,
                location_id=location_id,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


@mcp.tool()
async def update_student_status(student_id: int, status: str) -> str:
    """Change a student's status: Active, Frozen, or Inactive.

    Use when: "freeze student 1234 for the summer", "mark student 5678 as
    inactive - they moved away", "reinstate student 4321 from Frozen to
    Active".

    Example: update_student_status(student_id=1234, status="Frozen").
    """
    with audit_tool_call(
        "update_student_status",
        {"student_id": student_id, "status": status},
    ) as audit:
        try:
            payload = await _client().update_student_status(student_id, status)
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Prospects -------------------------------------------------------------


@mcp.tool()
async def list_prospects(
    page: int = 1,
    per_page: int = 50,
    status: str | None = None,
    location_id: int | None = None,
) -> str:
    """List prospects (leads in the trial funnel) at the school (paged).

    Use when: "show me all active trial prospects", "list leads from the
    Westside location this month", "what prospects are in Trial status?".

    Example: list_prospects(status="Trial", per_page=100).

    status filter accepts "Lead" / "Appointments" / "Trial" / "Archived".
    Pass status=None to include all.
    """
    with audit_tool_call(
        "list_prospects",
        {"page": page, "per_page": per_page, "status": status, "location_id": location_id},
    ) as audit:
        try:
            payload = await _client().list_prospects(
                page=page,
                per_page=per_page,
                status=status,
                location_id=location_id,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"prospects": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def get_prospect(prospect_id: int) -> str:
    """Fetch one prospect by id.

    Use when: "show me the full profile for prospect 4321", "what trial
    program is prospect 8765 on?".

    Example: get_prospect(prospect_id=4321).
    """
    with audit_tool_call("get_prospect", {"prospect_id": prospect_id}) as audit:
        try:
            payload = await _client().get_prospect(prospect_id)
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


@mcp.tool()
async def search_prospects(query: str, per_page: int = 50) -> str:
    """Search prospects by free-text (name / email / phone).

    Use when: "find prospect named Johnson", "look up lead by phone
    555-9988", "find trial prospect by email mike@...".

    Example: search_prospects(query="Johnson").
    """
    with audit_tool_call(
        "search_prospects",
        {"query": query, "per_page": per_page},
    ) as audit:
        try:
            payload = await _client().search_prospects(query, per_page=per_page)
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"prospects": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def create_prospect(
    first_name: str,
    last_name: str,
    email: str | None = None,
    phone: str | None = None,
    prospect_source: str | None = None,
    location_id: int | None = None,
) -> str:
    """Create a new prospect (lead) in the trial funnel.

    Use when: "I just spoke to a walk-in - add them as a Lead",
    "import this lead from a Facebook Lead Ad form",
    "add a new trial prospect from the website signup form".

    Example: create_prospect(first_name="Mike", last_name="Johnson",
    email="mike@example.com", phone="555-1234", prospect_source="Facebook Lead Ad",
    location_id=1).
    """
    with audit_tool_call(
        "create_prospect",
        {
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
            "prospect_source": prospect_source,
            "location_id": location_id,
        },
    ) as audit:
        try:
            payload = await _client().create_prospect(
                first_name=first_name,
                last_name=last_name,
                email=email,
                phone=phone,
                prospect_source=prospect_source,
                location_id=location_id,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Memberships -----------------------------------------------------------


@mcp.tool()
async def list_memberships(
    student_id: int | None = None,
    page: int = 1,
    per_page: int = 50,
) -> str:
    """List memberships, optionally filtered by student.

    Use when: "what memberships does student 1234 have?",
    "show me all active memberships across the school".

    Example: list_memberships(student_id=1234).
    """
    with audit_tool_call(
        "list_memberships",
        {"student_id": student_id, "page": page, "per_page": per_page},
    ) as audit:
        try:
            payload = await _client().list_memberships(
                student_id=student_id,
                page=page,
                per_page=per_page,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"memberships": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def get_membership(membership_id: int) -> str:
    """Fetch a single membership by id.

    Use when: "show me the details of membership 9988",
    "what are the terms of this membership plan?".

    Example: get_membership(membership_id=9988).
    """
    with audit_tool_call(
        "get_membership",
        {"membership_id": membership_id},
    ) as audit:
        try:
            payload = await _client().get_membership(membership_id)
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Recurring billings ----------------------------------------------------


@mcp.tool()
async def list_recurring_billings(
    student_id: int | None = None,
    page: int = 1,
    per_page: int = 50,
) -> str:
    """List recurring billings (EFT/credit-card autopay), optionally filtered by student.

    Use when: "what recurring billings does student 1234 have?",
    "show me all autopay plans across the school",
    "who has a recurring billing ending this month?".

    Example: list_recurring_billings(student_id=1234).
    """
    with audit_tool_call(
        "list_recurring_billings",
        {"student_id": student_id, "page": page, "per_page": per_page},
    ) as audit:
        try:
            payload = await _client().list_recurring_billings(
                student_id=student_id,
                page=page,
                per_page=per_page,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"recurring_billings": payload, "count": len(payload)})
        audit.set_result(out)
        return out


# --- Invoices --------------------------------------------------------------


@mcp.tool()
async def list_invoices(
    student_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = 1,
    per_page: int = 50,
) -> str:
    """List one-time invoices, optionally filtered by student or date range.

    Use when: "show me the invoices for student 1234",
    "list all pro-shop invoices from last month",
    "what one-time charges did we issue last week?".

    Dates are ISO-8601 (YYYY-MM-DD). Example: list_invoices(
    start_date="2026-07-01", end_date="2026-07-31").
    """
    with audit_tool_call(
        "list_invoices",
        {
            "student_id": student_id,
            "start_date": start_date,
            "end_date": end_date,
            "page": page,
            "per_page": per_page,
        },
    ) as audit:
        try:
            payload = await _client().list_invoices(
                student_id=student_id,
                start_date=start_date,
                end_date=end_date,
                page=page,
                per_page=per_page,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"invoices": payload, "count": len(payload)})
        audit.set_result(out)
        return out


# --- Classes, sessions, attendance -----------------------------------------


@mcp.tool()
async def list_classes(
    program_id: int | None = None,
    location_id: int | None = None,
) -> str:
    """List class definitions (the recurring class schedule).

    Use when: "what classes do we offer at the Westside location?",
    "show me all Adult Karate class definitions".

    Example: list_classes(program_id=3).
    """
    with audit_tool_call(
        "list_classes",
        {"program_id": program_id, "location_id": location_id},
    ) as audit:
        try:
            payload = await _client().list_classes(
                program_id=program_id,
                location_id=location_id,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"classes": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def list_class_sessions(
    class_id: int | None = None,
    location_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = 1,
    per_page: int = 50,
) -> str:
    """List scheduled class sessions in a date range.

    Use when: "what class sessions are scheduled for this week?",
    "show me the Tuesday Adult Karate sessions for next month".

    Dates are ISO-8601 (YYYY-MM-DD). Example: list_class_sessions(
    start_date="2026-07-14", end_date="2026-07-20", class_id=3).
    """
    with audit_tool_call(
        "list_class_sessions",
        {
            "class_id": class_id,
            "location_id": location_id,
            "start_date": start_date,
            "end_date": end_date,
            "page": page,
            "per_page": per_page,
        },
    ) as audit:
        try:
            payload = await _client().list_class_sessions(
                class_id=class_id,
                location_id=location_id,
                start_date=start_date,
                end_date=end_date,
                page=page,
                per_page=per_page,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"class_sessions": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def list_attendance(
    class_session_id: int | None = None,
    student_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = 1,
    per_page: int = 50,
) -> str:
    """List attendance records, filterable by class session, student, or date range.

    Use when: "who came to class session 4455 last Tuesday?",
    "what is student 1234's attendance record for the last 30 days?",
    "show me all no-shows for the Adult Karate class last week".

    Dates are ISO-8601 (YYYY-MM-DD).
    """
    with audit_tool_call(
        "list_attendance",
        {
            "class_session_id": class_session_id,
            "student_id": student_id,
            "start_date": start_date,
            "end_date": end_date,
            "page": page,
            "per_page": per_page,
        },
    ) as audit:
        try:
            payload = await _client().list_attendance(
                class_session_id=class_session_id,
                student_id=student_id,
                start_date=start_date,
                end_date=end_date,
                page=page,
                per_page=per_page,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"attendance": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def record_attendance(
    student_id: int,
    class_session_id: int,
    status: str = "present",
    notes: str | None = None,
) -> str:
    """Record an attendance entry for a student at a class session.

    Use when: "check student 1234 in for class session 4455",
    "mark student 5678 as late to class session 4455 with note 'traffic'".

    status is one of: present, absent, late, excused.

    Example: record_attendance(student_id=1234, class_session_id=4455,
    status="present", notes="Brought a friend to try out the class").
    """
    with audit_tool_call(
        "record_attendance",
        {
            "student_id": student_id,
            "class_session_id": class_session_id,
            "status": status,
            "notes": notes,
        },
    ) as audit:
        try:
            payload = await _client().record_attendance(
                student_id=student_id,
                class_session_id=class_session_id,
                status=status,
                notes=notes,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Belt promotions (martial-arts-specific) -------------------------------


@mcp.tool()
async def list_belt_promotions(
    student_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = 1,
    per_page: int = 50,
) -> str:
    """List belt-promotion history (martial-arts-specific feature).

    Use when: "show me student 1234's promotion history",
    "what promotions did we award last month?",
    "who got promoted to black belt in the last 5 years?".

    Dates are ISO-8601 (YYYY-MM-DD).
    """
    with audit_tool_call(
        "list_belt_promotions",
        {
            "student_id": student_id,
            "start_date": start_date,
            "end_date": end_date,
            "page": page,
            "per_page": per_page,
        },
    ) as audit:
        try:
            payload = await _client().list_belt_promotions(
                student_id=student_id,
                start_date=start_date,
                end_date=end_date,
                page=page,
                per_page=per_page,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"belt_promotions": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def create_belt_promotion(
    student_id: int,
    from_rank: str,
    to_rank: str,
    promotion_date: str,
    instructor_id: int | None = None,
    notes: str | None = None,
) -> str:
    """Record a belt promotion (rank advancement) for a student.

    Use when: "promote student 1234 from yellow belt to orange belt -
    tested on 2026-07-13",
    "record the black-belt promotion for student 5678 - tested yesterday
    by Master Johnson".

    Example: create_belt_promotion(student_id=1234, from_rank="Yellow",
    to_rank="Orange", promotion_date="2026-07-13", instructor_id=2,
    notes="Excellent form on all katas").
    """
    with audit_tool_call(
        "create_belt_promotion",
        {
            "student_id": student_id,
            "from_rank": from_rank,
            "to_rank": to_rank,
            "promotion_date": promotion_date,
            "instructor_id": instructor_id,
            "notes": notes,
        },
    ) as audit:
        try:
            payload = await _client().create_belt_promotion(
                student_id=student_id,
                from_rank=from_rank,
                to_rank=to_rank,
                promotion_date=promotion_date,
                instructor_id=instructor_id,
                notes=notes,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Programs, locations, staff --------------------------------------------


@mcp.tool()
async def list_programs() -> str:
    """List program definitions (e.g. Little Dragons, Adult Karate, BJJ).

    Use when: "what programs do we offer?",
    "give me the program_id for Adult Karate".

    Example: list_programs().
    """
    with audit_tool_call("list_programs", {}) as audit:
        try:
            payload = await _client().list_programs()
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"programs": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def list_locations() -> str:
    """List school branch locations.

    Use when: "what locations does this school operate?",
    "give me the location_id for the Westside dojo".

    Example: list_locations().
    """
    with audit_tool_call("list_locations", {}) as audit:
        try:
            payload = await _client().list_locations()
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"locations": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def list_staff(location_id: int | None = None) -> str:
    """List school staff (instructors, admins, front-desk).

    Use when: "who are the instructors at the Westside location?",
    "give me the staff_id for Master Johnson".

    Example: list_staff(location_id=1).
    """
    with audit_tool_call("list_staff", {"location_id": location_id}) as audit:
        try:
            payload = await _client().list_staff(location_id=location_id)
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"staff": payload, "count": len(payload)})
        audit.set_result(out)
        return out


# --- Communications, notes -------------------------------------------------


@mcp.tool()
async def list_communications(
    student_id: int | None = None,
    prospect_id: int | None = None,
    page: int = 1,
    per_page: int = 50,
) -> str:
    """List logged communications (email, SMS, call notes) for a student or prospect.

    Use when: "show me the email history for student 1234",
    "what was the last SMS sent to prospect 4321?".

    Pass either student_id or prospect_id, not both.
    """
    with audit_tool_call(
        "list_communications",
        {
            "student_id": student_id,
            "prospect_id": prospect_id,
            "page": page,
            "per_page": per_page,
        },
    ) as audit:
        try:
            payload = await _client().list_communications(
                student_id=student_id,
                prospect_id=prospect_id,
                page=page,
                per_page=per_page,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"communications": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def send_communication(
    channel: str,
    subject: str,
    body: str,
    student_id: int | None = None,
    prospect_id: int | None = None,
) -> str:
    """Log (and optionally send) a communication to a student or prospect.

    Use when: "send student 1234 a 'Welcome to the dojo' email",
    "log a phone-call follow-up with prospect 4321".

    channel is 'email' or 'sms'. Pass either student_id or prospect_id, not
    both. For SMS, the school must have SMS credits configured in Kicksite.
    """
    with audit_tool_call(
        "send_communication",
        {
            "channel": channel,
            "subject": subject,
            "body": body,
            "student_id": student_id,
            "prospect_id": prospect_id,
        },
    ) as audit:
        try:
            payload = await _client().send_communication(
                student_id=student_id,
                prospect_id=prospect_id,
                channel=channel,
                subject=subject,
                body=body,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


@mcp.tool()
async def list_notes(
    student_id: int | None = None,
    prospect_id: int | None = None,
    page: int = 1,
    per_page: int = 50,
) -> str:
    """List internal notes (free-text follow-up annotations) on a student or prospect.

    Use when: "what notes do we have on student 1234?",
    "show me the follow-up notes for prospect 4321".

    Pass either student_id or prospect_id, not both.
    """
    with audit_tool_call(
        "list_notes",
        {
            "student_id": student_id,
            "prospect_id": prospect_id,
            "page": page,
            "per_page": per_page,
        },
    ) as audit:
        try:
            payload = await _client().list_notes(
                student_id=student_id,
                prospect_id=prospect_id,
                page=page,
                per_page=per_page,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json({"notes": payload, "count": len(payload)})
        audit.set_result(out)
        return out


@mcp.tool()
async def create_note(
    body: str,
    student_id: int | None = None,
    prospect_id: int | None = None,
) -> str:
    """Create an internal note (free-text follow-up annotation) on a student or prospect.

    Use when: "add a note to student 1234 - 'Family emergency, will be
    back in 2 weeks'",
    "log a follow-up reminder on prospect 4321 - 'Call tomorrow at 5pm'".

    Pass either student_id or prospect_id, not both.
    """
    with audit_tool_call(
        "create_note",
        {"body": body, "student_id": student_id, "prospect_id": prospect_id},
    ) as audit:
        try:
            payload = await _client().create_note(
                body=body,
                student_id=student_id,
                prospect_id=prospect_id,
            )
        except KicksiteError as e:
            audit.set_error(e)
            raise
        out = _json(payload)
        audit.set_result(out)
        return out


def main() -> None:
    """Run the MCP server over stdio."""
    try:
        mcp.run()
    except KicksiteAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
