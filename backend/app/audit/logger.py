"""Whitelist-redacted audit writer. Raw ZK proofs, exact income, and secrets are stripped."""
import json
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
) -> str:
    event_id = f"aud_{uuid.uuid4().hex[:16]}"
    now = datetime.now(timezone.utc).isoformat()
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
