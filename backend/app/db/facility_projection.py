"""Transactional outbox registration and version-aware calendar status reads."""
import hashlib
import sqlite3
import uuid
from collections.abc import Sequence


def queue_projection(
    conn: sqlite3.Connection, resource_id: str, hour: str, stamp: str, *,
    request_id: str | None = None, bookings: Sequence[tuple[str, int]] = (),
    repair: bool = False, refresh_requests: bool = True,
) -> None:
    if repair and conn.execute("""
        SELECT 1 FROM facility_calendar_projections p
        JOIN facility_calendar_sync_jobs j USING (resource_id, slot_start_utc)
        WHERE p.resource_id = ? AND p.slot_start_utc = ?
          AND j.projection_version = p.desired_version
          AND j.status IN ('pending', 'running', 'reconciling', 'retrying', 'failed')
    """, (resource_id, hour)).fetchone():
        return

    event_id = "evt" + hashlib.sha256(f"zrent-facility:{resource_id}:{hour}".encode()).hexdigest()
    projection = conn.execute("""
        INSERT INTO facility_calendar_projections (
            resource_id, slot_start_utc, event_id, desired_version, applied_version, updated_at
        ) VALUES (?, ?, ?, 1, 0, ?)
        ON CONFLICT (resource_id, slot_start_utc) DO UPDATE
        SET desired_version = desired_version + 1, updated_at = excluded.updated_at
        RETURNING event_id, desired_version
    """, (resource_id, hour, event_id, stamp)).fetchone()
    version = projection["desired_version"]
    conn.execute("""
        INSERT INTO facility_calendar_sync_jobs (
            job_id, resource_id, slot_start_utc, event_id, projection_version, status,
            attempts, next_retry_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
    """, ("job_" + uuid.uuid4().hex, resource_id, hour, projection["event_id"], version, stamp, stamp, stamp))
    conn.executemany("""
        INSERT INTO facility_calendar_sync_links (
            request_id, resource_id, slot_start_utc, min_projection_version, booking_id, booking_version
        ) VALUES (?, ?, ?, ?, ?, ?)
    """, [(request_id, resource_id, hour, version, booking, booking_version)
          for booking, booking_version in bookings])
    if refresh_requests:
        refresh_linked_requests(conn, (resource_id, hour), stamp, excluding=request_id)


LATEST_REQUEST_LINK = """
    NOT EXISTS (
        SELECT 1 FROM facility_calendar_sync_links newer
        WHERE newer.request_id = l.request_id AND newer.booking_id = l.booking_id
          AND newer.booking_version > l.booking_version
    )
"""


def calendar_sync_status(
    conn: sqlite3.Connection, *, request_id: str | None = None, booking: sqlite3.Row | None = None,
) -> str:
    if booking is None:
        where, params = "l.request_id = ? AND " + LATEST_REQUEST_LINK, (request_id,)
    else:
        where, params = "l.booking_id = ? AND l.booking_version = ?", (booking["booking_id"], booking["version"])
    states = {row[0] for row in conn.execute(f"""
        SELECT CASE
            WHEN p.applied_version >= l.min_projection_version THEN 'synced'
            WHEN active.last_error_code IN ('calendar_reconciliation_unresolved', 'write_identity_missing',
                                            'calendar_mapping_missing') THEN 'failed'
            WHEN active.status = 'reconciling' AND active.attempts > 0 THEN 'retrying'
            WHEN active.status IS NOT NULL THEN 'pending'
            WHEN latest.status = 'failed' OR latest.last_error_code IN ('write_identity_missing',
                                                                       'calendar_mapping_missing') THEN 'failed'
            WHEN latest.status = 'retrying' THEN 'retrying'
            ELSE 'pending'
        END
        FROM facility_calendar_sync_links l
        JOIN facility_calendar_projections p USING (resource_id, slot_start_utc)
        JOIN facility_calendar_sync_jobs latest ON latest.resource_id = l.resource_id
            AND latest.slot_start_utc = l.slot_start_utc AND latest.projection_version = p.desired_version
        LEFT JOIN facility_calendar_sync_jobs active ON active.resource_id = l.resource_id
            AND active.slot_start_utc = l.slot_start_utc AND active.status = 'reconciling'
        WHERE {where}
    """, params)}
    return next((state for state in ("failed", "retrying", "pending", "synced") if state in states), "not_applicable")


def refresh_request_calendar(conn: sqlite3.Connection, request_id: str, stamp: str) -> None:
    request = conn.execute("SELECT version FROM requests WHERE request_id = ?", (request_id,)).fetchone()
    status = calendar_sync_status(conn, request_id=request_id)
    conn.execute("""
        UPDATE requests SET calendar_sync_status = ?, version = version + 1, updated_at = max(updated_at, ?)
        WHERE request_id = ? AND version = ? AND calendar_sync_status <> ?
    """, (status, stamp, request_id, request["version"], status))


def refresh_linked_requests(
    conn: sqlite3.Connection, key: tuple[str, str], stamp: str, *, excluding: str | None = None,
) -> None:
    # Check the effective link versions in the same transaction as the guarded worker result.
    requests = conn.execute(f"""
        SELECT DISTINCT l.request_id FROM facility_calendar_sync_links l
        WHERE l.resource_id = ? AND l.slot_start_utc = ?
          AND (? IS NULL OR l.request_id <> ?) AND {LATEST_REQUEST_LINK}
    """, (*key, excluding, excluding)).fetchall()
    for request in requests:
        refresh_request_calendar(conn, request["request_id"], stamp)
