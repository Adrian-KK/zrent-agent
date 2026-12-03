"""Whitelist-redacted audit writer. Raw ZK proofs, exact income, and secrets are stripped."""
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any


ALLOWED_METADATA_KEYS = frozenset({
    "roomId",
    "zoneId",
    "action",
    "version",
    "proofStatus",
    "businessStatus",
    "waitReason",
    "nextAction",
    "blockHash",
    "ruleVersion",
    "errorCode",
    "agentProfileId",
    "badgeStatus",
    "conversationId",
})

CALENDAR_SYNC_ERROR_CODES = frozenset({
    "write_identity_missing", "calendar_mapping_missing", "calendar_read_unavailable",
    "calendar_write_unavailable", "calendar_write_forbidden", "calendar_write_conflict",
    "calendar_write_unknown", "calendar_reconciliation_unresolved", "calendar_external_version_ahead",
})
CALENDAR_SYNC_COUNTERS = {"bookingVersion", "version", "attemptCount", "projectionVersion", "durationMs"}
CALENDAR_SYNC_CODES = {
    "action": {"facility_booking", "facility_cancel", "facility_reschedule"},
    "proofStatus": {"verified", "not_required"},
    "businessStatus": {"confirmed", "completed"},
    "calendarSyncStatus": {"not_applicable", "pending", "retrying", "failed", "synced"},
    "waitReason": {"none", "waiting_service"},
    "nextAction": {"none", "wait_service"},
    "errorCode": CALENDAR_SYNC_ERROR_CODES,
    "badgeStatus": {"active", "revoked", "card_hash_mismatch", "registry_unavailable"},
}

ACCESS_ACTIONS = {"passkey_options", "passkey_register", "terminal_challenge", "entry_options", "entry", "terminal_result"}
ACCESS_ERROR_CODES = {
    "invalid_input", "rate_limited", "not_found_or_not_owned", "stale_version", "idempotency_conflict",
    "challenge_already_consumed", "passkey_already_registered", "entry_already_used", "entry_window_closed",
    "entry_challenge_expired", "entry_verification_failed", "passkey_required", "residence_required",
    "registry_unavailable",
}


def _access_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "bookingVersion" and type(value) is int and value >= 1:
            safe[key] = value
        elif type(value) is str and (
            (key == "action" and value in ACCESS_ACTIONS) or (key == "errorCode" and value in ACCESS_ERROR_CODES)
            or (key == "facilityId" and re.fullmatch(r"[a-z0-9_-]{1,64}", value))
        ):
            safe[key] = value
    return safe


def _calendar_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, value in raw.items():
        if key in CALENDAR_SYNC_COUNTERS and type(value) is int and value >= 0:
            safe[key] = value
        elif type(value) is str:
            if value in CALENDAR_SYNC_CODES.get(key, ()) or (
                key in {"facilityId", "resourceId"} and re.fullmatch(r"[a-z0-9_-]{1,64}", value)
            ):
                safe[key] = value
    return safe


def redact_metadata(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not raw:
        return {}
    return {k: v for k, v in raw.items() if k in ALLOWED_METADATA_KEYS}


def write_audit_event(
    conn: sqlite3.Connection,
    *,
    trace_id: str,
    actor_type: str,
    event_type: str,
    outcome: str,
    request_id: str | None = None,
    operation_id: str | None = None,
    rule_version: str | None = None,
    metadata: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> str:
    event_id = f"aud_{uuid.uuid4().hex[:16]}"
    now = created_at or datetime.now(timezone.utc).isoformat()
    if event_type == "facility.calendar_discrepancy":
        safe_meta = {
            key: value for key, value in (metadata or {}).items()
            if key in {"facilityId", "resourceId", "startAt", "endAt", "errorCode"}
            and type(value) is str
        }
    elif event_type == "calendar.sync_result":
        safe_meta = _calendar_metadata(metadata or {})
    elif event_type == "property.occupancy_revoked":
        version = (metadata or {}).get("version")
        safe_meta = {"version": version} if type(version) is int and version >= 1 else {}
    elif event_type in {"access.registration_result", "access.entry_result"}:
        safe_meta = _access_metadata(metadata or {})
    else:
        safe_meta = redact_metadata(metadata)
    conn.execute(
        """
        INSERT INTO audit_events (
            event_id, trace_id, request_id, operation_id,
            actor_type, event_type, rule_version, outcome, metadata_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            trace_id,
            request_id,
            operation_id,
            actor_type,
            event_type,
            rule_version,
            outcome,
            json.dumps(safe_meta, ensure_ascii=False, sort_keys=True),
            now,
        ),
    )
    return event_id
