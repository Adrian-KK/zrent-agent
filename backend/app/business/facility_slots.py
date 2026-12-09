"""Compute and store short-lived offers from confirmed calendar coverage and SQLite rules."""
import asyncio
import json
import math
import sqlite3
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Lock

from app.audit.logger import write_audit_event
from app.business.facility_calendar import Availability, CalendarAvailability, CalendarBinding, configured_calendars
from app.business.facility_capacity import ensure_facility_slot
from app.business.facility_contracts import (
    FacilityResourceStatus, FacilitySlotOffer, FacilitySlotQuery, FacilitySlotQueryResponse,
)
from app.business.facility_time import HOUR, iter_open_intervals, new_york_text, utc_text
from app.db.database import Database
from app.db.facility_projection import queue_projection


QUERY_TIMEOUT = 10
OFFER_TTL = timedelta(seconds=120)
MAX_OFFERS = 50


class SlotQueryError(Exception):
    def __init__(self, code: str, retry_after: int | None = None, *, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.retry_after = retry_after


class SlotQueryLimiter:
    def __init__(self, limit: int = 30) -> None:
        self._limit = limit
        self._lock = Lock()
        self._windows: dict[str, tuple[datetime, int]] = {}

    def check(self, user_id: str, now: datetime) -> None:
        with self._lock:
            for user, (expires, _) in tuple(self._windows.items()):
                if expires <= now:
                    del self._windows[user]
            expires, count = self._windows.get(user_id, (now + timedelta(seconds=60), 0))
            if count >= self._limit:
                raise SlotQueryError("rate_limited", math.ceil((expires - now).total_seconds()))
            self._windows[user_id] = expires, count + 1


@dataclass(frozen=True)
class Selection:
    facility_id: str
    resource_id: str
    atomics: tuple[str, ...]
    timezone: str
    kind: str
    capacity: int
    rule_version: int
    windows: tuple[tuple[int, int], ...]
    durations: tuple[int, ...]


def read_query_plan(
    conn: sqlite3.Connection, query: FacilitySlotQuery, override: dict[str, str],
) -> tuple[tuple[Selection, ...], tuple[CalendarBinding, ...]]:
    rows = conn.execute("""
        SELECT f.facility_id, f.timezone, f.enabled AS facility_enabled, r.*,
               res.resource_id, res.kind, res.capacity, res.enabled
        FROM facilities f JOIN facility_rule_versions r
            ON r.facility_id = f.facility_id AND r.rule_version = f.current_rule_version
        LEFT JOIN facility_resources res ON res.facility_id = f.facility_id
        WHERE f.facility_id IN (SELECT value FROM json_each(?))
        ORDER BY f.facility_id, res.resource_id
    """, (json.dumps(query.facilityIds),)).fetchall()
    if {row["facility_id"] for row in rows} != set(query.facilityIds):
        raise SlotQueryError("invalid_input", message="facilityIds: select IDs from the facility catalog")
    if query.durationMinutes == 120 and not any(120 in json.loads(row["allowed_durations_json"]) for row in rows):
        raise SlotQueryError("invalid_input", message="durationMinutes: unsupported by the selected facilities")

    active = {row["resource_id"]: row for row in rows if row["facility_enabled"] and row["enabled"]}
    member_rows = conn.execute("""
        SELECT composite_id, member_id FROM facility_resource_members
        WHERE facility_id IN (SELECT value FROM json_each(?))
        ORDER BY member_id
    """, (json.dumps(query.facilityIds),))
    members = defaultdict(list)
    for member in member_rows:
        members[member["composite_id"]].append(member["member_id"])

    selections = []
    atomic_ids = set()
    court_mode = query.preferences.courtMode if query.preferences else None
    for resource, row in active.items():
        composite = row["kind"] == "composite"
        if row["facility_id"] == "basketball" and court_mode and (court_mode == "full") != composite:
            continue
        atomics = tuple(members[resource]) if composite else (resource,)
        if (composite and len(atomics) != 2) or not all(member in active for member in atomics):
            continue
        atomic_ids.update(atomics)
        # A combination has no capacity of its own and offers one place when all members are free.
        selections.append(Selection(
            row["facility_id"], resource, atomics, row["timezone"], row["kind"], row["capacity"] or 1,
            row["rule_version"],
            tuple((int(w["startLocal"][:2]), int(w["endLocal"][:2]))
                  for w in json.loads(row["opening_windows_json"])),
            tuple(json.loads(row["allowed_durations_json"])),
        ))
    if len(atomic_ids) > 16:
        raise SlotQueryError("invalid_input", message="facilityIds: select facilities with at most 16 resources")
    bindings = tuple(
        CalendarBinding(
            active[resource]["facility_id"], resource,
            override.get(resource), active[resource]["timezone"],
        )
        for resource in sorted(atomic_ids)
    )
    return tuple(selections), bindings


class FacilitySlotQueries:
    def __init__(
        self, db: Database, calendar: CalendarAvailability, clock: Callable[[], datetime], calendar_map: str, local_schedule: bool = False,
    ) -> None:
        self.db = db
        self.calendar = calendar
        self.clock = clock
        self.limiter = SlotQueryLimiter()
        self.local_schedule = local_schedule
        try:
            self.calendar_map = configured_calendars(calendar_map)
        except ValueError:
            self.local_schedule = False
            self.calendar_map = {}

    def is_site_resource(self, resource: str) -> bool:
        return self.local_schedule and resource not in self.calendar_map and resource in {
            "basketball-1-left", "basketball-1-right", "basketball-2-left", "basketball-2-right",
            "pool-lane-access-1", "tennis-court-1", "tennis-court-2", "board-game-room-1",
        }

    async def query(self, user_id: str, query: FacilitySlotQuery) -> FacilitySlotQueryResponse:
        now = self.clock()
        self.limiter.check(user_id, now)
        if query.timeMax <= now:
            raise SlotQueryError("invalid_input", message="timeMax: must be in the future")
        query_id = "fq_" + uuid.uuid4().hex
        deadline = time.monotonic() + QUERY_TIMEOUT
        try:
            async with asyncio.timeout(QUERY_TIMEOUT):
                plan, bindings = await asyncio.to_thread(self._plan, query)
                external = [b for b in bindings if not self.is_site_resource(b.resource_id)]
                coverage = await self.calendar.lookup(
                    query_id, external, query.timeMin, query.timeMax, query.durationMinutes,
                ) if external else {}
                return await asyncio.to_thread(
                    self._persist, user_id, query_id, query, plan, bindings, coverage, deadline,
                )
        except TimeoutError:
            raise SlotQueryError("availability_unknown") from None
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            raise SlotQueryError("availability_unknown") from None

    def _plan(self, query):
        with self.db.read() as conn:
            conn.execute("BEGIN")
            return read_query_plan(conn, query, self.calendar_map)

    def _persist(self, user_id, query_id, query, plan, bindings, coverage: Availability, deadline):
        with self.db.write_transaction() as conn:
            now = self.clock()
            checked_at = datetime.fromisoformat(utc_text(now))
            if (plan, bindings) != read_query_plan(conn, query, self.calendar_map):
                raise SlotQueryError("availability_unknown")
            statuses = [
                FacilityResourceStatus(resourceId=b.resource_id, status=(
                    "ok" if self.is_site_resource(b.resource_id) or coverage.get(b.resource_id) is not None else "unknown"
                )) for b in bindings
            ]
            if statuses and all(item.status == "unknown" for item in statuses):
                raise SlotQueryError("availability_unknown")
            partial = any(item.status == "unknown" for item in statuses)
            options = []
            for selection in plan:
                if query.durationMinutes not in selection.durations or any(
                    not self.is_site_resource(resource) and coverage.get(resource) is None for resource in selection.atomics
                ):
                    continue
                blocked = self._blocked_intervals(conn, selection, query)
                capacity_remaining = self._capacity_remaining(conn, selection, query)
                # An ok result covers the range. Rebuild free hours from SQLite if the
                # projected busy/free hours disagree with the committed SQLite snapshot.
                for start, end in iter_open_intervals(
                    query.timeMin, query.timeMax, query.durationMinutes,
                    now=now, opening_windows=selection.windows, blackouts=blocked,
                ):
                    remaining = min(
                        capacity_remaining.get(start + index * HOUR, selection.capacity)
                        for index in range(query.durationMinutes // 60)
                    )
                    if remaining > 0:
                        options.append((start, end, selection, remaining))

            self._audit_discrepancies(conn, query, plan, coverage, now)
            options.sort(key=lambda item: (item[0], item[2].facility_id, item[2].resource_id))
            items = [
                self._store_offer(conn, query_id, user_id, selection, start, end, checked_at, remaining)
                for start, end, selection, remaining in options[:MAX_OFFERS]
            ]
            if time.monotonic() >= deadline:
                raise SlotQueryError("availability_unknown")
            return FacilitySlotQueryResponse(
                queryId=query_id, queryStatus="partial" if partial else "complete",
                warningCode="availability_unknown" if partial else None,
                resourceStatuses=statuses, truncated=len(options) > MAX_OFFERS, items=items,
            )

    @staticmethod
    def _blocked_intervals(conn, selection, query, resources=None):
        atomics = selection.atomics if resources is None else resources
        blackout_ids = (*atomics, selection.resource_id) if resources is None else atomics
        return [
            (datetime.fromisoformat(row["start_utc"]), datetime.fromisoformat(row["end_utc"]))
            for row in conn.execute("""
                WITH atomic_ids AS (SELECT value FROM json_each(:atomics)),
                occupied AS (
                    SELECT resource_id, slot_start_utc FROM facility_exclusive_allocations
                    WHERE resource_id IN atomic_ids AND slot_start_utc >= :lower AND slot_start_utc < :upper
                    UNION ALL
                    SELECT resource_id, slot_start_utc FROM facility_capacity_slots
                    WHERE resource_id IN atomic_ids AND slot_start_utc >= :lower AND slot_start_utc < :upper
                      AND reserved >= CASE WHEN :projected THEN 1 ELSE capacity END
                )
                SELECT start_utc, end_utc FROM facility_blackouts
                WHERE facility_id = :facility AND status = 'active' AND end_utc > :lower AND start_utc < :upper
                  AND (resource_id IS NULL OR resource_id IN (SELECT value FROM json_each(:blackout_ids)))
                UNION ALL
                SELECT s.slot_start_utc, s.slot_end_utc FROM occupied
                JOIN facility_slots s USING (resource_id, slot_start_utc)
            """, {
                "facility": selection.facility_id, "lower": utc_text(query.timeMin), "upper": utc_text(query.timeMax),
                "atomics": json.dumps(atomics), "blackout_ids": json.dumps(blackout_ids), "projected": resources is not None,
            })
        ]

    @staticmethod
    def _capacity_remaining(conn, selection, query):
        if selection.kind != "capacity":
            return {}
        return {
            datetime.fromisoformat(row["slot_start_utc"]): row["remaining"]
            for row in conn.execute("""
                SELECT slot_start_utc, capacity - reserved AS remaining FROM facility_capacity_slots
                WHERE resource_id = ? AND slot_start_utc >= ? AND slot_start_utc < ?
            """, (selection.resource_id, utc_text(query.timeMin), utc_text(query.timeMax)))
        }

    def _audit_discrepancies(self, conn, query, plan, coverage, now):
        seen = set()
        for selection in plan:
            for resource in selection.atomics:
                intervals = coverage.get(resource)
                if resource in seen or intervals is None:
                    continue
                seen.add(resource)
                blocked = self._blocked_intervals(conn, selection, query, (resource,))
                for start, end in iter_open_intervals(
                    query.timeMin, query.timeMax, 60, now=now, opening_windows=selection.windows,
                ):
                    sqlite_free = not any(start < right and left < end for left, right in blocked)
                    calendar_free = any(left <= start and end <= right for left, right in intervals)
                    if sqlite_free != calendar_free:
                        hour, stamp = utc_text(start), utc_text(now)
                        ensure_facility_slot(conn, resource, hour)
                        queue_projection(conn, resource, hour, stamp, repair=True)
                        write_audit_event(
                            conn, trace_id="trc_" + uuid.uuid4().hex, actor_type="system",
                            event_type="facility.calendar_discrepancy", outcome="reconcile",
                            metadata={
                                "facilityId": selection.facility_id, "resourceId": resource,
                                "startAt": hour, "endAt": utc_text(end),
                                "errorCode": "calendar_availability_mismatch",
                            },
                            created_at=stamp,
                        )

    @staticmethod
    def _store_offer(conn, query_id, user_id, selection, start, end, checked_at, remaining):
        offer_id = "offer_" + uuid.uuid4().hex
        expires_at = min(checked_at + OFFER_TTL, start)
        conn.execute("""
            INSERT INTO facility_slot_offers (
                offer_id, query_id, owner_user_id, facility_id, selected_resource_id,
                atomic_resource_ids_json, start_utc, end_utc, timezone, checked_at, expires_at,
                quantity, remaining_snapshot, rule_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
        """, (
            offer_id, query_id, user_id, selection.facility_id, selection.resource_id,
            json.dumps(selection.atomics), utc_text(start), utc_text(end),
            selection.timezone, utc_text(checked_at), utc_text(expires_at),
            remaining, selection.rule_version,
        ))
        return FacilitySlotOffer(
            slotOfferId=offer_id, facilityId=selection.facility_id, resourceId=selection.resource_id,
            resourceIds=list(selection.atomics), startAt=new_york_text(start), endAt=new_york_text(end),
            timezone=selection.timezone, quantity=1, ruleVersion=selection.rule_version,
            remaining=remaining, checkedAt=new_york_text(checked_at), expiresAt=new_york_text(expires_at),
        )
