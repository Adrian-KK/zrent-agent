"""Atomic-hour inventory changes inside the caller's SQLite write transaction."""
import sqlite3
from datetime import datetime

from app.business.facility_time import HOUR, TIMEZONE_NAME, utc_text


class CapacityConflict(Exception):
    """A claim could not fit the current inventory or rule version."""


class CapacityConsistencyError(RuntimeError):
    """The allocation and its stock counter disagree. Roll back the transaction."""


def ensure_facility_slot(conn: sqlite3.Connection, resource_id: str, slot_start_utc: str) -> None:
    conn.execute("""
        INSERT INTO facility_slots (resource_id, slot_start_utc, slot_end_utc, timezone)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (resource_id, slot_start_utc) DO NOTHING
    """, (resource_id, slot_start_utc, utc_text(datetime.fromisoformat(slot_start_utc) + HOUR), TIMEZONE_NAME))


def claim_capacity_slot(
    conn: sqlite3.Connection, *, resource_id: str, slot_start_utc: str, booking_id: str,
    capacity: int, current_rule_version: int, frozen_rule_version: int,
) -> None:
    if frozen_rule_version != current_rule_version:
        raise CapacityConflict
    ensure_facility_slot(conn, resource_id, slot_start_utc)
    conn.execute("""
        INSERT INTO facility_capacity_slots (resource_id, slot_start_utc, capacity, reserved, rule_version)
        VALUES (?, ?, ?, 0, ?)
        ON CONFLICT (resource_id, slot_start_utc) DO NOTHING
    """, (resource_id, slot_start_utc, capacity, current_rule_version))
    claimed = conn.execute("""
        UPDATE facility_capacity_slots SET reserved = reserved + 1
        WHERE resource_id = ? AND slot_start_utc = ? AND rule_version = ?
          AND reserved + 1 BETWEEN 0 AND capacity
    """, (resource_id, slot_start_utc, current_rule_version))
    if claimed.rowcount != 1:
        raise CapacityConflict
    conn.execute("""
        INSERT INTO facility_capacity_allocations (resource_id, slot_start_utc, booking_id, quantity)
        VALUES (?, ?, ?, 1)
    """, (resource_id, slot_start_utc, booking_id))


def release_capacity_slot(
    conn: sqlite3.Connection, *, resource_id: str, slot_start_utc: str, booking_id: str,
) -> None:
    key = (resource_id, slot_start_utc, booking_id)
    if not conn.execute("""
        SELECT 1 FROM facility_capacity_allocations
        WHERE resource_id = ? AND slot_start_utc = ? AND booking_id = ?
    """, key).fetchone():
        raise CapacityConsistencyError("Capacity allocation is missing.")
    released = conn.execute("""
        UPDATE facility_capacity_slots SET reserved = reserved - 1
        WHERE resource_id = ? AND slot_start_utc = ? AND reserved - 1 BETWEEN 0 AND capacity
    """, key[:2])
    if released.rowcount != 1:
        raise CapacityConsistencyError("Capacity counter could not be decremented.")
    deleted = conn.execute("""
        DELETE FROM facility_capacity_allocations
        WHERE resource_id = ? AND slot_start_utc = ? AND booking_id = ?
    """, key)
    if deleted.rowcount != 1:
        raise CapacityConsistencyError("Capacity allocation could not be deleted.")
