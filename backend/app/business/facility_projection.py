"""Single-step worker for the facility calendar outbox."""
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from app.audit.logger import CALENDAR_SYNC_ERROR_CODES, write_audit_event
from app.business.facility_time import new_york_text, utc_text
from app.db.database import Database
from app.db.facility_projection import refresh_linked_requests


logger = logging.getLogger(__name__)
LEASE = timedelta(seconds=60)
BACKOFF = (5, 30, 120, 600)
CACHE_TTL = timedelta(minutes=5)
PROJECTION_TYPE = "projectionType"
PROJECTION_VERSION = "projectionVersion"


class CalendarTransportError(Exception):
    """An observed failure with a known outcome, safe to classify without its raw details."""

    def __init__(self, code: str, *, retryable: bool = True, retry_after: int = 0):
        self.code = code if code in CALENDAR_SYNC_ERROR_CODES else "calendar_write_unavailable"
        self.retryable = retryable
        self.retry_after = retry_after
        super().__init__(self.code)


class CalendarWriteUncertain(Exception):
    """A mutation may still be in flight or may already have been applied."""

    def __init__(self, retry_after: int = 0):
        self.retry_after = retry_after
        super().__init__("calendar_write_unknown")


class CalendarNotModified(Exception):
    """The provider confirmed the supplied read ETag."""


class CalendarWriteTransport(Protocol):
    destination: str

    def read_event(
        self, event_id: str, if_none_match: str | None = None,
    ) -> tuple[str | None, dict | None]: ...

    def upsert_event(self, event_id: str, body: dict, etag: str | None) -> str: ...


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def event_digest(body: dict) -> str | None:
    """Normalize the provider's RFC3339 formatting and hash only the managed fields."""
    try:
        if body.get("status", "confirmed") != "confirmed" or body.get("attendees"):
            return None
        managed = {field: body[field] for field in ("summary", "description", "start", "end", "extendedProperties")}
        properties = managed["extendedProperties"]
        if not isinstance(properties, dict) or properties.get("shared") or set(properties) - {"private", "shared"}:
            return None
        managed["extendedProperties"] = {"private": properties["private"]}
        managed["transparency"] = body.get("transparency", "opaque")
        for field in ("start", "end"):
            point = managed[field]
            managed[field] = {"dateTime": utc_text(datetime.fromisoformat(point["dateTime"])),
                              "timeZone": point["timeZone"]}
        return _digest(managed)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _external_version(body: dict) -> int:
    properties = body.get("extendedProperties")
    private = properties.get("private") if isinstance(properties, dict) else None
    version = private.get(PROJECTION_VERSION) if isinstance(private, dict) else None
    return int(version) if isinstance(version, str) and re.fullmatch(r"[1-9][0-9]{0,18}", version) else 0


@dataclass(frozen=True)
class ExternalEvent:
    etag: str | None
    digest: str | None = None
    version: int = 0


def _key(job: sqlite3.Row) -> tuple[str, str]:
    return job["resource_id"], job["slot_start_utc"]


class FacilityProjectionWorker:
    def __init__(
        self, db: Database, transport_for: Callable[[str], CalendarWriteTransport], clock: Callable[[], datetime],
    ):
        self.db = db
        self.transport_for = transport_for
        self.clock = clock
        self._cache: OrderedDict[tuple[str, str], tuple[datetime, ExternalEvent]] = OrderedDict()

    def claim(self) -> sqlite3.Row | None:
        """Acquire a lease. A prior write marker survives takeover and permits only reads."""
        with self.db.write_transaction() as conn:
            now = self.clock()
            stamp = utc_text(now)
            job = conn.execute("""
                SELECT j.* FROM facility_calendar_sync_jobs j
                JOIN facility_calendar_projections p USING (resource_id, slot_start_utc)
                WHERE j.next_retry_at <= ? AND (
                    (j.status IN ('running', 'reconciling') AND (j.lease_until IS NULL OR j.lease_until <= ?)
                     AND (j.last_error_code IS NULL OR j.last_error_code <> 'calendar_reconciliation_unresolved'))
                    OR
                    (j.status IN ('pending', 'retrying') AND j.projection_version = p.desired_version
                     AND NOT EXISTS (
                         SELECT 1 FROM facility_calendar_sync_jobs holder
                         WHERE holder.resource_id = j.resource_id AND holder.slot_start_utc = j.slot_start_utc
                           AND holder.status IN ('running', 'reconciling')
                     ))
                )
                ORDER BY j.next_retry_at, j.job_id LIMIT 1
            """, (stamp, stamp)).fetchone()
            if job is None:
                return None
            status = "reconciling" if job["write_fingerprint"] else "running"
            attempts = 0 if status == "reconciling" and job["status"] == "running" else job["attempts"]
            dispatch = str(uuid.uuid4())
            job = conn.execute("""
                UPDATE facility_calendar_sync_jobs SET status = ?, attempts = ?, dispatch_id = ?,
                    lease_until = ?, dispatched_at = ?, updated_at = ?
                WHERE job_id = ? AND dispatch_id IS ? AND (lease_until IS NULL OR lease_until <= ?)
                RETURNING *
            """, (status, attempts, dispatch, utc_text(now + LEASE), stamp, stamp,
                  job["job_id"], job["dispatch_id"], stamp)).fetchone()
            if job is None:
                return None
            if status == "running":
                job = self._coalesce(conn, job, stamp)
            refresh_linked_requests(conn, _key(job), stamp)
            return job

    @staticmethod
    def _owned(conn: sqlite3.Connection, job: sqlite3.Row, stamp: str) -> sqlite3.Row | None:
        return conn.execute("""
            SELECT * FROM facility_calendar_sync_jobs WHERE job_id = ? AND dispatch_id = ?
                AND status IN ('running', 'reconciling') AND lease_until > ?
        """, (job["job_id"], job["dispatch_id"], stamp)).fetchone()

    @staticmethod
    def _coalesce(conn: sqlite3.Connection, job: sqlite3.Row, stamp: str) -> sqlite3.Row:
        desired = conn.execute("""
            SELECT desired_version FROM facility_calendar_projections WHERE resource_id = ? AND slot_start_utc = ?
        """, _key(job)).fetchone()[0]
        if desired > job["projection_version"]:
            conn.execute("""
                UPDATE facility_calendar_sync_jobs SET status = 'superseded', dispatch_id = NULL,
                    lease_until = NULL, updated_at = ? WHERE job_id = ? AND dispatch_id = ? AND write_fingerprint IS NULL
            """, (stamp, job["job_id"], job["dispatch_id"]))
            job = conn.execute("""
                UPDATE facility_calendar_sync_jobs SET status = 'running', dispatch_id = ?, lease_until = ?,
                    dispatched_at = ?, updated_at = ?
                WHERE resource_id = ? AND slot_start_utc = ? AND projection_version = ?
                  AND status IN ('pending', 'retrying') AND write_fingerprint IS NULL
                RETURNING *
            """, (job["dispatch_id"], job["lease_until"], stamp, stamp, *_key(job), desired)).fetchone()
        conn.execute("""
            UPDATE facility_calendar_sync_jobs SET status = 'superseded', updated_at = ?
            WHERE resource_id = ? AND slot_start_utc = ? AND projection_version < ?
              AND status IN ('pending', 'retrying') AND write_fingerprint IS NULL
        """, (stamp, *_key(job), job["projection_version"]))
        return job

    @staticmethod
    def _event(conn: sqlite3.Connection, job: sqlite3.Row) -> dict:
        slot = conn.execute("""
            SELECT r.kind, r.label, s.slot_start_utc, s.slot_end_utc, s.timezone,
                coalesce(c.reserved, 0) AS reserved, coalesce(c.capacity, r.capacity) AS capacity,
                coalesce(c.rule_version, f.current_rule_version) AS rule_version,
                x.booking_id IS NOT NULL AS occupied,
                (f.enabled = 0 OR r.enabled = 0 OR EXISTS (
                    SELECT 1 FROM facility_blackouts b
                    WHERE b.facility_id = r.facility_id AND b.status = 'active'
                      AND (b.resource_id IS NULL OR b.resource_id = r.resource_id)
                      AND b.start_utc < s.slot_end_utc AND b.end_utc > s.slot_start_utc
                )) AS closed
            FROM facility_slots s
            JOIN facility_resources r USING (resource_id)
            JOIN facilities f USING (facility_id)
            LEFT JOIN facility_capacity_slots c USING (resource_id, slot_start_utc)
            LEFT JOIN facility_exclusive_allocations x USING (resource_id, slot_start_utc)
            WHERE s.resource_id = ? AND s.slot_start_utc = ?
        """, _key(job)).fetchone()
        capacity = slot["kind"] == "capacity"
        reserved = slot["reserved"] if capacity else int(slot["occupied"])
        availability = "Closed" if slot["closed"] else "Reserved" if reserved else "Available"
        label = "ZRent Soccer Field" if job["resource_id"] == "soccer-field-1" else slot["label"]
        details = f"{label}\n{availability}"
        if capacity:
            details += f"\nReserved: {reserved}/{slot['capacity']}\nRule version: {slot['rule_version']}"
        return {
            "summary": label, "description": details,
            "start": {"dateTime": new_york_text(datetime.fromisoformat(slot["slot_start_utc"])),
                      "timeZone": slot["timezone"]},
            "end": {"dateTime": new_york_text(datetime.fromisoformat(slot["slot_end_utc"])),
                    "timeZone": slot["timezone"]},
            "transparency": "opaque" if reserved or slot["closed"] else "transparent",
            "extendedProperties": {"private": {
                PROJECTION_VERSION: str(job["projection_version"]), PROJECTION_TYPE: slot["kind"],
            }},
        }

    def _read(
        self, transport: CalendarWriteTransport, job: sqlite3.Row, *, force: bool = False,
    ) -> ExternalEvent:
        key = (transport.destination, job["event_id"])
        cached = self._cache.pop(key, None)
        if cached and self.clock() >= cached[0]:
            cached = None
        with self.db.read() as conn:
            stored_etag = conn.execute("""
                SELECT external_etag FROM facility_calendar_projections WHERE resource_id = ? AND slot_start_utc = ?
            """, _key(job)).fetchone()[0]
        condition = cached[1].etag if cached else stored_etag
        if force:
            condition = None
        try:
            etag, body = transport.read_event(job["event_id"], condition)
        except CalendarNotModified:
            if not condition:
                raise CalendarTransportError("calendar_read_unavailable") from None
            if cached and condition == cached[1].etag:
                self._remember(key, cached[1])
                return cached[1]
            etag, body = transport.read_event(job["event_id"])
        if body is None:
            return ExternalEvent(None)
        if not etag or not isinstance(body, dict):
            raise CalendarTransportError("calendar_read_unavailable")
        external = ExternalEvent(etag, event_digest(body), _external_version(body))
        self._remember(key, external)
        return external

    def _remember(self, key: tuple[str, str], event: ExternalEvent) -> None:
        self._cache[key] = (self.clock() + CACHE_TTL, event)
        self._cache.move_to_end(key)
        while len(self._cache) > 256:
            self._cache.popitem(last=False)

    def run_once(self) -> bool:
        """Process one key and return whether work was claimed."""
        job = self.claim()
        if job is None:
            return False
        try:
            transport = self.transport_for(job["resource_id"])
            external = self._read(transport, job, force=job["last_error_code"] == "calendar_write_conflict")
        except CalendarTransportError as error:
            self._finish_error(job, error)
            return True
        except Exception:
            self._finish_error(job, CalendarTransportError("calendar_read_unavailable"))
            return True

        with self.db.write_transaction() as conn:
            now = self.clock()
            stamp = utc_text(now)
            owned = self._owned(conn, job, stamp)
            if owned is None:
                return True
            if owned["status"] == "reconciling":
                prior = _digest((transport.destination, external.digest))
                if external.etag and external.version == owned["projection_version"] and prior == owned["write_fingerprint"]:
                    self._applied(conn, owned, now, external.etag)
                else:
                    self._reconcile_later(conn, owned, now)
                return True

            job = self._coalesce(conn, owned, stamp)
            body = self._event(conn, job)
            digest = event_digest(body)
            if external.version > job["projection_version"]:
                self._failure(conn, job, now, CalendarTransportError("calendar_external_version_ahead", retryable=False))
                return True
            if (external.etag and external.digest == digest) or (
                external.etag is None and body["transparency"] == "transparent"
            ):
                self._applied(conn, job, now, external.etag)
                return True
            marked = conn.execute("""
                UPDATE facility_calendar_sync_jobs SET dispatched_at = ?, write_fingerprint = ?, updated_at = ?
                WHERE job_id = ? AND dispatch_id = ? AND lease_until > ? AND status = 'running'
            """, (stamp, _digest((transport.destination, digest)), stamp, job["job_id"], job["dispatch_id"], stamp))
            if marked.rowcount != 1:
                raise RuntimeError("Calendar dispatch lease was lost before writing")

        try:
            etag = transport.upsert_event(job["event_id"], body, external.etag)
            if not etag:
                raise CalendarWriteUncertain()
        except CalendarTransportError as error:
            self._finish_error(job, error)
        except CalendarWriteUncertain as error:
            self._mark_uncertain(job, error.retry_after)
        except Exception:
            self._mark_uncertain(job, 0)
        else:
            with self.db.write_transaction() as conn:
                now = self.clock()
                current = self._owned(conn, job, utc_text(now))
                if current is not None:
                    self._applied(conn, current, now, etag)
            # Every subsequent comparison still performs an external read.
            self._remember((transport.destination, job["event_id"]), ExternalEvent(etag, digest, job["projection_version"]))
        return True

    def _finish_error(self, job: sqlite3.Row, error: CalendarTransportError) -> None:
        with self.db.write_transaction() as conn:
            now = self.clock()
            current = self._owned(conn, job, utc_text(now))
            if current is None:
                return
            if error.code in ("write_identity_missing", "calendar_mapping_missing"):
                # Configuration is recoverable and does not spend a provider attempt.
                status = "reconciling" if current["write_fingerprint"] and current["status"] == "reconciling" else "pending"
                self._settle(conn, current, now, status, current["attempts"], BACKOFF[0], error.code)
            elif current["status"] == "reconciling":
                self._reconcile_later(conn, current, now, error.retry_after)
            else:
                self._failure(conn, current, now, error)

    def _failure(
        self, conn: sqlite3.Connection, job: sqlite3.Row, now: datetime, error: CalendarTransportError,
    ) -> None:
        attempts = job["attempts"] + 1
        delay = max(BACKOFF[min(attempts, len(BACKOFF)) - 1], error.retry_after)
        status = "retrying" if error.retryable and attempts < len(BACKOFF) else "failed"
        self._settle(conn, job, now, status, attempts, delay, error.code)

    def _mark_uncertain(self, job: sqlite3.Row, retry_after: int) -> None:
        with self.db.write_transaction() as conn:
            now = self.clock()
            current = self._owned(conn, job, utc_text(now))
            if current is not None:
                self._settle(conn, current, now, "reconciling", 0, max(BACKOFF[0], retry_after), "calendar_write_unknown")

    def _reconcile_later(
        self, conn: sqlite3.Connection, job: sqlite3.Row, now: datetime, retry_after: int = 0,
    ) -> None:
        attempts = job["attempts"] + 1
        exhausted = attempts >= len(BACKOFF)
        code = "calendar_reconciliation_unresolved" if exhausted else "calendar_write_unknown"
        delay = max(BACKOFF[min(attempts, len(BACKOFF) - 1)], retry_after)
        self._settle(conn, job, now, "reconciling", attempts, delay, code)

    def _applied(self, conn: sqlite3.Connection, job: sqlite3.Row, now: datetime, etag: str | None) -> None:
        version = job["projection_version"]
        updated = conn.execute("""
            UPDATE facility_calendar_projections SET applied_version = ?, external_etag = ?,
                last_error_code = NULL, updated_at = ?
            WHERE resource_id = ? AND slot_start_utc = ? AND applied_version <= ? AND desired_version >= ?
        """, (version, etag, utc_text(now), *_key(job), version, version))
        if updated.rowcount != 1:
            raise RuntimeError("Calendar projection version cannot be applied")
        self._settle(conn, job, now, "synced", job["attempts"] + 1, 0, None)

    @staticmethod
    def _settle(
        conn: sqlite3.Connection, job: sqlite3.Row, now: datetime,
        status: str, attempts: int, delay: int, code: str | None,
    ) -> None:
        stamp = utc_text(now)
        changed = conn.execute("""
            UPDATE facility_calendar_sync_jobs SET status = ?, attempts = ?, last_error_code = ?, next_retry_at = ?,
                dispatch_id = NULL, lease_until = NULL, updated_at = ?,
                write_fingerprint = CASE WHEN ? = 'reconciling' THEN write_fingerprint ELSE NULL END
            WHERE job_id = ? AND dispatch_id = ? AND lease_until > ?
        """, (status, attempts, code, utc_text(now + timedelta(seconds=delay)), stamp,
              status, job["job_id"], job["dispatch_id"], stamp))
        if changed.rowcount != 1:
            raise RuntimeError("Calendar projection lease cannot be settled")
        if code:
            conn.execute("""
                UPDATE facility_calendar_projections SET last_error_code = ?, updated_at = ?
                WHERE resource_id = ? AND slot_start_utc = ?
            """, (code, stamp, *_key(job)))
        refresh_linked_requests(conn, _key(job), stamp)
        failed = status == "failed" or code in (
            "calendar_reconciliation_unresolved", "write_identity_missing", "calendar_mapping_missing",
        )
        visible = "failed" if failed else "retrying" if status == "reconciling" and attempts else {
            "reconciling": "pending",
        }.get(status, status)
        facility_id = conn.execute("""
            SELECT facility_id FROM facility_resources WHERE resource_id = ?
        """, (job["resource_id"],)).fetchone()[0]
        metadata = {
            "facilityId": facility_id, "resourceId": job["resource_id"],
            "calendarSyncStatus": visible, "attemptCount": attempts, "projectionVersion": job["projection_version"],
            "durationMs": max(0, int((now - datetime.fromisoformat(job["dispatched_at"])).total_seconds() * 1000)),
        }
        if code:
            metadata["errorCode"] = code
        write_audit_event(conn, trace_id=job["dispatch_id"], actor_type="system", event_type="calendar.sync_result",
                          outcome=visible, metadata=metadata, created_at=stamp)
        if failed and (job["last_error_code"] != code or attempts == len(BACKOFF)):
            logger.warning("Facility calendar sync requires attention (%s).", code)

    def retry_failed(self, resource_id: str, hour: str) -> bool:
        """Retry a settled failure, or reopen the read budget of an unresolved write."""
        with self.db.write_transaction() as conn:
            stamp = utc_text(self.clock())
            job = conn.execute("""
                SELECT j.job_id, j.status FROM facility_calendar_sync_jobs j
                JOIN facility_calendar_projections p USING (resource_id, slot_start_utc)
                WHERE j.resource_id = ? AND j.slot_start_utc = ? AND j.next_retry_at <= ? AND (
                    (j.status = 'reconciling' AND j.last_error_code = 'calendar_reconciliation_unresolved')
                    OR (j.status = 'failed' AND j.projection_version = p.desired_version)
                )
                ORDER BY j.status = 'reconciling' DESC LIMIT 1
            """, (resource_id, hour, stamp)).fetchone()
            if job is None:
                return False
            conn.execute("""
                UPDATE facility_calendar_sync_jobs SET status = ?, attempts = 0,
                    last_error_code = NULL, next_retry_at = ?, updated_at = ? WHERE job_id = ?
            """, ("pending" if job["status"] == "failed" else "reconciling", stamp, stamp, job["job_id"]))
            conn.execute("""
                UPDATE facility_calendar_projections SET last_error_code = NULL, updated_at = ?
                WHERE resource_id = ? AND slot_start_utc = ?
            """, (stamp, resource_id, hour))
            refresh_linked_requests(conn, (resource_id, hour), stamp)
            return True
