"""E2 worker, Calendar wire contract and booking isolation with injected providers."""
import hashlib
import json
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.audit.logger import write_audit_event
from app.business.facility_calendar import CalendarAvailability, configured_calendars
from app.business.facility_calendar_write import GoogleCalendarWriteTransport
from app.business.facility_capacity import ensure_facility_slot
from app.business.facility_contracts import FacilityCatalogResponse, FacilitySlotQuery
from app.business.facility_projection import BACKOFF, CACHE_TTL, LEASE, FacilityProjectionWorker
from app.business.facility_time import utc_text
from app.config import REPO_ROOT, Settings
from app.db import database
from app.db.facilities import FACILITY_SCHEMA_SQL, RESOURCE_TABLE_SQL, SOCCER_CALENDAR_ID
from app.db.facility_projection import queue_projection
from app.facility_sync_worker import main as worker_command
from app.main import create_app
from test_facilities_d2 import NOW, SOCCER, URL, FakeCalendar, error
from test_facilities_d3 import RENTER, START_UTC, env, offer, read_request, submit
from test_facilities_d4 import all_rows, booking, details, make_booking, prepare_reschedule
from test_facilities_e1 import (
    AT_10, AT_11, GYM, blackout_body, cancel, inventory, mark_mapped, offer_id,
    property_headers, property_post, request_slots, slots, utc_key,
)
from test_parking_reviews import HOLDER_KEY, seed_residence


MAPPING = f"{SOCCER}={SOCCER_CALENDAR_ID}"
EVENT_ID = "evt" + hashlib.sha256(f"zrent-facility:{SOCCER}:{START_UTC}".encode()).hexdigest()
READ_TOKEN = "read-test-identity"
WRITE_TOKEN = "write-test-identity"


class ProcessStopped(BaseException):
    pass


class CalendarAPI:
    """Google v3 recorder with ETag preconditions and scripted known/unknown outcomes."""

    def __init__(self):
        self.events = {}
        self.reads = []
        self.writes = []
        self.serial = 0
        self.faults = deque()
        self.on_read = None
        self.on_write = None
        self.on_updated = None
        self.accessible = True

    def set_event(self, event_id, body):
        self.serial += 1
        self.events[event_id] = {"id": event_id, **body, "etag": f'"{self.serial}"'}
        return self.events[event_id]

    def __call__(self, request):
        root = f"/calendar/v3/calendars/{SOCCER_CALENDAR_ID}/events"
        assert request.url.path == root or request.url.path.startswith(root + "/evt")
        if request.headers["Authorization"] != f"Bearer {WRITE_TOKEN}":
            return httpx.Response(403)
        if request.url.path == root and request.method == "GET":
            assert request.url.params["fields"] == "kind"
            return httpx.Response(200 if self.accessible else 404, json={"kind": "calendar#events"})
        if request.method == "GET":
            event_id = request.url.path.rsplit("/", 1)[-1]
            condition = request.headers.get("If-None-Match")
            self.reads.append((event_id, condition))
            if self.on_read:
                hook, self.on_read = self.on_read, None
                hook()
            current = self.events.get(event_id)
            if current is None:
                return httpx.Response(404)
            if current["etag"] == condition:
                return httpx.Response(304)
            return httpx.Response(200, json=current)
        assert request.method in ("PATCH", "POST") and request.url.params["sendUpdates"] == "none"
        body = json.loads(request.content)
        event_id = body.pop("id") if request.method == "POST" else request.url.path.rsplit("/", 1)[-1]
        condition = request.headers.get("If-Match")
        self.writes.append((request.method, event_id, condition, body))
        if self.on_write:
            hook, self.on_write = self.on_write, None
            hook()
        fault = self.faults.popleft() if self.faults else None
        if isinstance(fault, tuple):
            return httpx.Response(fault[0], headers={"Retry-After": str(fault[1])}, text="opaque provider failure")
        if fault == "timeout":
            raise httpx.ReadTimeout("opaque provider failure")
        current = self.events.get(event_id)
        if request.method == "PATCH" and (current is None or current["etag"] != condition):
            return httpx.Response(412)
        if request.method == "POST" and current:
            return httpx.Response(409)
        result = self.set_event(event_id, body)
        if self.on_updated:
            hook, self.on_updated = self.on_updated, None
            hook()
        if fault == "lost":
            raise httpx.RemoteProtocolError("opaque provider failure")
        if fault == "crash":
            raise ProcessStopped()
        return httpx.Response(200, json=result)


@pytest.fixture
def writer(env):
    api = CalendarAPI()
    with httpx.Client(base_url="https://www.googleapis.com/calendar/v3/", transport=httpx.MockTransport(api)) as client:
        transport = GoogleCalendarWriteTransport(
            client, SOCCER_CALENDAR_ID, lambda *_: {"Authorization": f"Bearer {WRITE_TOKEN}"}, lambda: env.clock.now,
        )
        make_worker = lambda: FacilityProjectionWorker(env.db, lambda _resource: transport, lambda: env.clock.now)
        yield SimpleNamespace(api=api, transport=transport, worker=make_worker(), make_worker=make_worker, client=client)


def queue(env, resource=SOCCER, hour=START_UTC):
    with env.db.write_transaction() as conn:
        ensure_facility_slot(conn, resource, hour)
        queue_projection(conn, resource, hour, utc_text(env.clock.now))


def jobs(env, resource=SOCCER, hour=START_UTC):
    return all_rows(env, "facility_calendar_sync_jobs", "resource_id = ? AND slot_start_utc = ?", (resource, hour))


def projection(env, resource=SOCCER, hour=START_UTC):
    return all_rows(env, "facility_calendar_projections", "resource_id = ? AND slot_start_utc = ?", (resource, hour))[0]


def tick(env, seconds):
    env.clock.now += timedelta(seconds=seconds)


def managed(version=1, *, availability="Reserved", transparency="opaque"):
    return {
        "summary": "ZRent Soccer Field", "description": f"ZRent Soccer Field\n{availability}",
        "start": {"dateTime": "2026-12-04T10:00:00-05:00", "timeZone": "America/New_York"},
        "end": {"dateTime": "2026-12-04T11:00:00-05:00", "timeZone": "America/New_York"},
        "transparency": transparency,
        "extendedProperties": {"private": {"projectionType": "exclusive", "projectionVersion": str(version)}},
    }


@pytest.mark.parametrize("value", [
    f"{SOCCER}=", f"{MAPPING},{MAPPING}", f"{MAPPING},{GYM}={SOCCER_CALENDAR_ID}", f"{MAPPING}!",
    f"basketball-full-1={SOCCER_CALENDAR_ID}", f"{SOCCER}=primary",
])
def test_invalid_mapping_rejects_every_entry_and_sends_no_query(env, tmp_path, value):
    with pytest.raises(ValueError, match="Invalid facility calendar mapping"):
        configured_calendars(value)
    fake = FakeCalendar()
    app = create_app(
        settings=Settings(_env_file=None, zrent_db_path=str(tmp_path / "invalid-map.sqlite"),
                          zrent_enable_facilities=True, zrent_facility_calendar_map=value),
        facility_clock=lambda: NOW, facility_calendar=CalendarAvailability(URL, None, transport=httpx.MockTransport(fake)),
    )
    with TestClient(app) as client:
        error(request_slots(SimpleNamespace(client=client), "soccer"), 503, "availability_unknown")
    assert fake.calls == []


def test_real_mapping_from_environment_and_partial_query(tmp_path, monkeypatch):
    monkeypatch.delenv("ZRENT_FACILITY_CALENDAR_MAP", raising=False)
    default_mapping = Settings(_env_file=None).zrent_facility_calendar_map
    assert set(configured_calendars(default_mapping)) == {SOCCER, GYM}
    assert f"ZRENT_FACILITY_CALENDAR_MAP={default_mapping}\n" in (
        REPO_ROOT / "backend/.env.example"
    ).read_text(encoding="utf-8")
    monkeypatch.setenv("ZRENT_FACILITY_CALENDAR_MAP", MAPPING)
    fake = FakeCalendar()

    async def read_only(request):
        assert request.headers["Authorization"] == f"Bearer {READ_TOKEN}"
        return await fake(request)

    settings = Settings(_env_file=None, zrent_db_path=str(tmp_path / "mapping.sqlite"), zrent_enable_facilities=True)
    availability = CalendarAvailability(URL, READ_TOKEN, transport=httpx.MockTransport(read_only), poll_interval=0)
    app = create_app(settings=settings, facility_clock=lambda: NOW, facility_calendar=availability)
    service = app.state.zrent_service
    spec = FacilitySlotQuery.model_validate({
        "facilityIds": ["soccer", "gym"], "timeMin": AT_10, "timeMax": AT_11, "durationMinutes": 60,
    })
    assert configured_calendars(settings.zrent_facility_calendar_map) == {SOCCER: SOCCER_CALENDAR_ID}
    assert {item.resource_id: item.calendar_id for item in service.facility_queries._plan(spec)[1]} == {
        SOCCER: SOCCER_CALENDAR_ID, GYM: None,
    }
    with TestClient(app) as client:
        context = SimpleNamespace(client=client)
        response = request_slots(context, ["soccer", "gym"])
        assert response.status_code == 200
        data = response.json()
        assert data["resourceStatuses"] == [{"resourceId": GYM, "status": "unknown"},
                                            {"resourceId": SOCCER, "status": "ok"}]
        assert data["warningCode"] == "availability_unknown" and {item["resourceId"] for item in data["items"]} == {SOCCER}
        assert fake.calls == ["card", "SendMessage"]
        assert fake.query["resourceIds"] == [SOCCER] and fake.query["timezone"] == "America/New_York"
        assert SOCCER_CALENDAR_ID not in json.dumps(fake.query)
        service.facility_queries.calendar_map.clear()
        error(request_slots(context, "soccer"), 503, "availability_unknown")
        assert fake.calls == ["card", "SendMessage"]


def test_empty_schema_binding_and_catalog_boundary(env):
    with env.db.write_transaction() as conn:
        resources = conn.execute("SELECT resource_id, calendar_id FROM facility_resources").fetchall()
        assert len(resources) == 12
        assert [(item[0], item[1]) for item in resources if item[1] is not None] == [(SOCCER, SOCCER_CALENDAR_ID)]
        with pytest.raises(sqlite3.IntegrityError, match="facility_soccer_calendar_required"):
            conn.execute("UPDATE facility_resources SET calendar_id = NULL, enabled = 0 WHERE resource_id = ?", (SOCCER,))
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    response = env.client.get("/api/facilities", headers=RENTER)
    assert len(FacilityCatalogResponse.model_validate(response.json()).items) == 6
    assert all(value not in response.text for value in ("calendarId", SOCCER_CALENDAR_ID, "credentials"))


def test_e1_null_seed_migrates_with_existing_booking_and_outbox(env, tmp_path, monkeypatch):
    schema = RESOURCE_TABLE_SQL.replace(
        "    CONSTRAINT facility_soccer_calendar_required CHECK (\n"
        "        resource_id <> 'soccer-field-1' OR (calendar_id IS NOT NULL AND calendar_id <> '')\n    ),\n", "",
    ).replace("enabled = 0 OR kind = 'composite' OR calendar_id IS NOT NULL",
              "enabled = 0 OR kind = 'composite' OR calendar_id IS NOT NULL\n"
              "        OR (facility_id = 'soccer' AND resource_id = 'soccer-field-1')")
    assert schema != RESOURCE_TABLE_SQL and "facility_soccer_calendar_required" not in schema
    monkeypatch.setattr(env.settings, "zrent_db_path", str(tmp_path / "e1.sqlite"))
    real_seed = database.seed_soccer

    def legacy_seed(conn):
        real_seed(conn)
        conn.execute("UPDATE facility_resources SET calendar_id = NULL WHERE resource_id = ?", (SOCCER,))

    with monkeypatch.context() as old:
        old.setattr(database, "seed_soccer", legacy_seed)
        old.setattr(database, "FACILITY_SCHEMA_SQL", FACILITY_SCHEMA_SQL.replace(RESOURCE_TABLE_SQL, schema))
        old.setattr(database, "ADDED_COLUMNS", {key: value for key, value in database.ADDED_COLUMNS.items()
                                              if key != "facility_calendar_sync_jobs"})
        old_app = env.make_app()
    with TestClient(old_app) as client:
        svc = old_app.state.zrent_service
        legacy = SimpleNamespace(**(vars(env) | {"client": client, "svc": svc, "db": svc.db}))
        mark_mapped(legacy, SOCCER)
        seed_residence(client, room_id="B02", holder_key=HOLDER_KEY, suffix="a")
        made = make_booking(legacy, "legacy")
        old_tables = {table: all_rows(legacy, table) for table in (
            "facility_resources", "facility_resource_members", "facility_bookings", "facility_exclusive_allocations",
            "facility_calendar_projections", "facility_calendar_sync_links", "requests",
        )}
        old_jobs = jobs(legacy)
        assert "write_fingerprint" not in old_jobs[0]
        assert next(row for row in old_tables["facility_resources"] if row["resource_id"] == SOCCER)["calendar_id"] is None

    for _ in range(2):
        upgraded = env.make_app()
        with TestClient(upgraded) as client:
            current = SimpleNamespace(client=client, db=upgraded.state.zrent_service.db)
            for table, before in old_tables.items():
                after = all_rows(current, table)
                if table == "facility_resources":
                    before = [{**row, "calendar_id": SOCCER_CALENDAR_ID} if row["resource_id"] == SOCCER else row
                              for row in before]
                # Rebuilding the parent table preserves values and keys, but rowid is not a public contract.
                assert sorted(json.dumps(row, sort_keys=True) for row in after) == sorted(
                    json.dumps(row, sort_keys=True) for row in before
                )
            assert jobs(current) == [{**job, "write_fingerprint": None} for job in old_jobs]
            assert details(current, made["data"]["bookingId"]).json()["status"] == "confirmed"
            with current.db.read() as conn:
                assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_concurrent_claim_latest_only_and_expired_undispatched_lease(env, writer):
    queue(env)
    queue(env)
    start = Barrier(2)

    def claim(worker):
        start.wait(timeout=5)
        return worker.claim()

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(claim, worker) for worker in (writer.worker, writer.make_worker())]
        results = [attempt.result(timeout=5) for attempt in attempts]
    [first] = [result for result in results if result is not None]
    earlier, latest = jobs(env)
    assert earlier["status"] == "superseded" and latest["status"] == "running"
    assert first["dispatch_id"] == latest["dispatch_id"] and first["projection_version"] == 2
    assert latest["dispatched_at"] == utc_text(NOW) and latest["lease_until"] == utc_text(NOW + LEASE)
    assert latest["write_fingerprint"] is None
    with pytest.raises(sqlite3.IntegrityError), env.db.write_transaction() as conn:
        conn.execute("UPDATE facility_calendar_sync_jobs SET status = 'reconciling' WHERE job_id = ?",
                     (earlier["job_id"],))
    assert writer.make_worker().claim() is None
    tick(env, int(LEASE.total_seconds()))
    taken = writer.make_worker().claim()
    assert taken["job_id"] == first["job_id"] and taken["dispatch_id"] != first["dispatch_id"]
    with env.db.read() as conn:
        assert writer.worker._owned(conn, first, utc_text(env.clock.now)) is None
    assert writer.api.writes == []


def test_main_path_reloads_latest_version_before_write_and_has_redacted_audit(env, writer):
    made = make_booking(env, "coalesce")
    booking_id = made["data"]["bookingId"]
    writer.api.on_read = lambda: queue(env)

    def check_dispatch():
        old, current = jobs(env)
        assert old["status"] == "superseded" and current["status"] == "running"
        assert current["dispatched_at"] and current["write_fingerprint"]

    writer.api.on_write = check_dispatch
    assert writer.worker.run_once()
    assert [job["status"] for job in jobs(env)] == ["superseded", "synced"]
    current = projection(env)
    assert current["applied_version"] == current["desired_version"] == 2
    etag, event = writer.transport.read_event(EVENT_ID)
    assert etag == current["external_etag"]
    assert all(value not in json.dumps(event) for value in (booking_id, made["requestId"], SOCCER, HOLDER_KEY))
    assert [write[:3] for write in writer.api.writes] == [("POST", EVENT_ID, None)]
    assert event["extendedProperties"] == {"private": {"projectionType": "exclusive", "projectionVersion": "2"}}
    assert "Reserved" in event["description"] and event["start"]["timeZone"] == "America/New_York"
    assert not writer.worker.run_once() and list(writer.api.events) == [EVENT_ID]
    assert details(env, booking_id).json()["calendarSyncStatus"] == "synced"
    status = read_request(env, made["requestId"])
    assert (status["calendarSyncStatus"], status["businessStatus"], status["version"]) == ("synced", "confirmed", 5)
    [audit] = all_rows(env, "audit_events", "event_type = 'calendar.sync_result'")
    assert set(json.loads(audit["metadata_json"])) == {
        "facilityId", "resourceId", "calendarSyncStatus", "attemptCount", "projectionVersion", "durationMs",
    }


def test_zero_event_no_create_then_transparent_update_and_reuse(env, writer):
    queue(env)
    assert writer.worker.run_once() and writer.api.writes == []
    made = make_booking(env, "round-trip")
    assert writer.worker.run_once()
    booking_id = made["data"]["bookingId"]
    cancel(env, booking_id, "release")
    assert writer.worker.run_once()
    assert writer.api.events[EVENT_ID]["transparency"] == "transparent"
    assert writer.api.events[EVENT_ID]["description"].endswith("Available")
    assert count_allocations(env) == 0 and booking(env, booking_id)["status"] == "cancelled"
    newer = make_booking(env, "reuse")
    assert writer.worker.run_once()
    assert [call[:2] for call in writer.api.writes] == [("POST", EVENT_ID), ("PATCH", EVENT_ID), ("PATCH", EVENT_ID)]
    assert writer.api.events[EVENT_ID]["transparency"] == "opaque"
    assert details(env, newer["data"]["bookingId"]).json()["calendarSyncStatus"] == "synced"


def count_allocations(env):
    return len(all_rows(env, "facility_exclusive_allocations"))


@pytest.mark.parametrize("limits", [(0, 0, 0, 0), (12, 0, 0, 700)])
def test_known_failures_four_attempts_retry_after_and_explicit_retry(env, writer, caplog, limits):
    made = make_booking(env, "retry")
    ref = made["data"]["bookingId"]
    writer.api.faults.extend((429, limit) for limit in limits)
    assert details(env, ref).json()["calendarSyncStatus"] == "pending"
    for attempt, delay in enumerate(map(max, BACKOFF, limits), 1):
        assert writer.worker.run_once()
        [job] = jobs(env)
        status = "retrying" if attempt < len(BACKOFF) else "failed"
        assert (job["attempts"], job["status"]) == (attempt, status)
        assert job["next_retry_at"] == utc_text(env.clock.now + timedelta(seconds=delay))
        assert details(env, ref).json()["calendarSyncStatus"] == status
        assert read_request(env, made["requestId"])["calendarSyncStatus"] == status
        assert booking(env, ref)["status"] == "confirmed" and count_allocations(env) == 1
        assert not writer.worker.run_once()
        tick(env, delay)
    assert not writer.worker.run_once()
    assert "calendar_write_unavailable" in caplog.text and "opaque provider failure" not in caplog.text
    assert writer.worker.retry_failed(SOCCER, START_UTC)
    # A user cancellation can land between explicit retry and dispatch; the worker recomputes from SQLite.
    cancel(env, ref, "cancel-after-retry")
    assert writer.worker.run_once()
    assert len(writer.api.writes) == 4 and writer.api.events == {}
    assert jobs(env)[0]["status"] == "superseded" and jobs(env)[-1]["status"] == "synced"
    assert details(env, ref).json()["calendarSyncStatus"] == "synced"


def test_lost_response_blocks_second_write_and_reconciles_before_new_desired_version(env, writer):
    made = make_booking(env, "lost")
    booking_id = made["data"]["bookingId"]
    writer.api.faults.append("lost")
    writer.api.on_write = lambda: cancel(env, booking_id, "cancel-in-flight")
    assert writer.worker.run_once()
    old, new = jobs(env)
    assert (old["status"], new["status"]) == ("reconciling", "pending")
    assert old["write_fingerprint"] and projection(env)["applied_version"] == 0
    assert not writer.make_worker().run_once()
    assert len(writer.api.writes) == 1 and booking(env, booking_id)["status"] == "cancelled"
    tick(env, BACKOFF[0])
    restarted = writer.make_worker()
    assert restarted.run_once()
    assert projection(env)["applied_version"] == 1 and len(writer.api.writes) == 1
    assert details(env, booking_id).json()["calendarSyncStatus"] == "pending"
    assert restarted.run_once()
    assert projection(env)["applied_version"] == 2
    assert len(writer.api.events) == 1 and writer.api.events[EVENT_ID]["transparency"] == "transparent"
    assert details(env, booking_id).json()["calendarSyncStatus"] == "synced"


def test_uncertain_write_exhausts_reads_keeps_key_and_allows_only_manual_reconciliation(env, writer, caplog):
    made = make_booking(env, "uncertain")
    ref = made["data"]["bookingId"]
    writer.api.faults.append("timeout")
    assert writer.worker.run_once()
    assert jobs(env)[0]["status"] == "reconciling"
    assert details(env, ref).json()["calendarSyncStatus"] == "pending"
    for delay in BACKOFF:
        assert not writer.worker.run_once()
        tick(env, delay)
        assert writer.worker.run_once()
        assert len(writer.api.writes) == 1
    [failed] = jobs(env)
    assert failed["status"] == "reconciling" and failed["attempts"] == 4
    assert failed["last_error_code"] == "calendar_reconciliation_unresolved"
    assert details(env, ref).json()["calendarSyncStatus"] == "failed"
    assert "calendar_reconciliation_unresolved" in caplog.text
    assert booking(env, ref)["status"] == "confirmed" and count_allocations(env) == 1
    cancel(env, ref, "cancel-during-failure")
    tick(env, BACKOFF[-1])
    assert not writer.make_worker().run_once()
    assert writer.worker.retry_failed(SOCCER, START_UTC)
    writer.api.set_event(EVENT_ID, managed())  # The provider eventually confirms the original mutation.
    assert writer.worker.run_once() and len(writer.api.writes) == 1
    assert writer.worker.run_once() and projection(env)["applied_version"] == 2
    assert details(env, ref).json()["calendarSyncStatus"] == "synced"


def test_worker_death_after_send_restarts_in_read_only_recovery(env, writer):
    make_booking(env, "crash")
    writer.api.faults.append("crash")
    with pytest.raises(ProcessStopped):
        writer.worker.run_once()
    [job] = jobs(env)
    assert job["status"] == "running" and job["write_fingerprint"]
    assert not writer.make_worker().run_once()
    tick(env, int(LEASE.total_seconds()))
    assert writer.make_worker().run_once()
    assert jobs(env)[0]["status"] == "synced" and len(writer.api.writes) == 1


def test_old_response_after_takeover_cannot_overwrite_new_link_or_applied_version(env, writer):
    made = make_booking(env, "late")
    ref = made["data"]["bookingId"]
    completed, release = Event(), Event()

    def pause_after_update():
        completed.set()
        assert release.wait(timeout=15)

    writer.api.on_updated = pause_after_update
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            stale = pool.submit(writer.worker.run_once)
            try:
                assert completed.wait(timeout=5)
                cancel(env, ref, "later")
                cancel_request = all_rows(env, "requests", "action = 'facility_cancel'")[0]["request_id"]
                tick(env, int(LEASE.total_seconds()))
                replacement = writer.make_worker()
                assert replacement.run_once() and projection(env)["applied_version"] == 1
                assert replacement.run_once() and projection(env)["applied_version"] == 2
                snapshot = read_request(env, cancel_request)
            finally:
                release.set()
            assert stale.result(timeout=5)
    finally:
        release.set()
    assert read_request(env, cancel_request) == snapshot
    assert projection(env)["applied_version"] == 2 and len(writer.api.writes) == 2
    assert details(env, ref).json()["bookingVersion"] == 2


@pytest.mark.parametrize("start_with_event", [False, True])
def test_conflict_or_duplicate_refreshes_etag_before_conditional_write(env, writer, start_with_event):
    make_booking(env, "conflict")
    if start_with_event:
        writer.api.set_event(EVENT_ID, managed(version=0, availability="Closed"))
    writer.api.on_write = lambda: writer.api.set_event(EVENT_ID, managed(version=0, availability="Stale"))
    assert writer.worker.run_once()
    assert jobs(env)[0]["last_error_code"] == "calendar_write_conflict"
    assert projection(env)["applied_version"] == 0
    competing_etag = writer.api.events[EVENT_ID]["etag"]
    tick(env, BACKOFF[0])
    assert writer.worker.run_once()
    assert writer.api.reads[-1] == (EVENT_ID, None)
    assert writer.api.writes[-1][:3] == ("PATCH", EVENT_ID, competing_etag)
    assert len(writer.api.events) == 1 and projection(env)["applied_version"] == 1


def test_external_version_ahead_and_inaccessible_calendar_fail_closed(env, writer):
    queue(env)
    writer.api.accessible = False
    assert writer.worker.run_once()
    assert jobs(env)[0]["status"] == "failed" and projection(env)["applied_version"] == 0
    writer.api.accessible = True
    writer.api.set_event(EVENT_ID, managed(version=9))
    queue(env)
    assert writer.worker.run_once()
    assert jobs(env)[-1]["last_error_code"] == "calendar_external_version_ahead"
    assert projection(env)["applied_version"] == 0 and writer.api.writes == []


def test_capacity_projection_uses_current_rows_after_blackout_lift(env, writer, property_headers):
    mark_mapped(env, GYM)
    made = make_booking(env, "capacity", offered=offer_id(slots(env, "gym"), GYM))
    assert writer.worker.run_once()
    event_id = projection(env, GYM)["event_id"]
    assert writer.api.events[event_id]["description"].endswith("Reserved: 1/15\nRule version: 1")
    cancel(env, made["data"]["bookingId"], "capacity-clear")
    closed = property_post(env, property_headers, "gym", "blackouts", "close", blackout_body(1, GYM))
    assert closed.status_code == 200, closed.text
    assert writer.worker.run_once() and writer.api.events[event_id]["transparency"] == "opaque"
    assert "Closed" in writer.api.events[event_id]["description"]
    for version, capacity in ((2, 19), (3, 21)):
        updated = property_post(env, property_headers, "gym", "rules", f"cap-{version}",
                                {"resourceId": GYM, "capacity": capacity, "expectedRuleVersion": version})
        assert updated.status_code == 200, updated.text
    assert (inventory(env, GYM)["capacity"], inventory(env, GYM)["rule_version"]) == (15, 1)
    before = projection(env, GYM)["desired_version"]
    lifted = property_post(env, property_headers, "gym", f"blackouts/{closed.json()['blackoutId']}/lift",
                           "open", {"expectedVersion": 1, "expectedRuleVersion": 4})
    assert lifted.status_code == 200, lifted.text
    row = inventory(env, GYM)
    assert (row["capacity"], row["reserved"], row["rule_version"]) == (21, 0, 5)
    assert projection(env, GYM)["desired_version"] == before + 1
    assert writer.worker.run_once()
    etag, saved = writer.transport.read_event(event_id)
    assert saved["transparency"] == "transparent" and etag == projection(env, GYM)["external_etag"]
    assert saved["description"].endswith(f"Reserved: {row['reserved']}/{row['capacity']}\nRule version: {row['rule_version']}")
    assert booking(env, made["data"]["bookingId"])["status"] == "cancelled"


def test_legacy_busy_event_does_not_consume_capacity_and_repair_is_deduplicated(env, writer):
    env.svc.facility_queries.calendar_map[SOCCER] = SOCCER_CALENDAR_ID
    writer.api.set_event(EVENT_ID, managed(version=0))
    env.fake.data = lambda data: {**data, "results": [{"resourceId": SOCCER, "status": "ok", "intervals": []}]}
    for _ in range(2):
        availability = request_slots(env, ["soccer", "gym"], end=AT_11)
        assert availability.status_code == 200
        assert [(item["resourceId"], item["remaining"]) for item in availability.json()["items"]] == [(SOCCER, 1)]
    assert len(jobs(env)) == 1 and count_allocations(env) == 0
    assert all_rows(env, "facility_bookings") == []
    assert writer.worker.run_once()
    etag, event = writer.transport.read_event(EVENT_ID)
    assert event["transparency"] == "transparent" and event["description"].endswith("Available")
    assert projection(env)["external_etag"] == etag and count_allocations(env) == 0


def test_cache_validates_etag_and_recovers_without_cached_body(env, writer):
    made = make_booking(env, "cache")
    assert writer.worker.run_once()
    first_tag = projection(env)["external_etag"]
    cancel(env, made["data"]["bookingId"], "cache-invalidate")
    assert writer.worker.run_once()
    assert writer.api.reads[-1] == (EVENT_ID, first_tag)
    new_tag = projection(env)["external_etag"]
    assert new_tag != first_tag and writer.api.events[EVENT_ID]["transparency"] == "transparent"
    env.clock.now += CACHE_TTL
    queue(env)
    writer.api.faults.append("lost")
    read_count = len(writer.api.reads)
    assert writer.worker.run_once()
    assert writer.api.reads[read_count:] == [(EVENT_ID, new_tag), (EVENT_ID, None)]
    tick(env, BACKOFF[0])
    restarted = writer.make_worker()
    assert restarted.run_once()
    assert writer.api.reads[-1] == (EVENT_ID, new_tag)
    assert projection(env)["applied_version"] == 3
    assert writer.api.writes[-1][:2] == ("PATCH", EVENT_ID)


@pytest.mark.parametrize("identity_mode", ["mock", "google"])
def test_worker_is_explicit_opt_in_and_missing_identity_never_confirms(env, monkeypatch, capsys, identity_mode):
    made = make_booking(env, "identity")
    ref = made["data"]["bookingId"]
    monkeypatch.setenv("ZRENT_DB_PATH", env.db.db_path)
    monkeypatch.setenv("ZRENT_FACILITY_CALENDAR_MAP", MAPPING)
    monkeypatch.setenv("ZRENT_CALENDAR_WRITE_TRANSPORT", identity_mode)
    monkeypatch.delenv("ZRENT_CALENDAR_WRITE_CREDENTIALS", raising=False)
    monkeypatch.setenv("ZRENT_FACILITY_SYNC_WORKER", "0")
    before = jobs(env)
    assert worker_command([], clock=lambda: env.clock.now) == 0 and jobs(env) == before
    assert "disabled" in capsys.readouterr().out
    monkeypatch.setenv("ZRENT_FACILITY_SYNC_WORKER", "1")
    assert worker_command([], clock=lambda: env.clock.now) == 0
    [job] = jobs(env)
    assert (job["status"], job["attempts"], job["last_error_code"]) == ("pending", 0, "write_identity_missing")
    assert projection(env)["applied_version"] == 0
    assert booking(env, ref)["status"] == "confirmed" and count_allocations(env) == 1
    assert details(env, ref).status_code == 200


def test_missing_write_identity_during_reconciliation_keeps_lock(env, writer, monkeypatch):
    made = make_booking(env, "lost-identity")
    writer.api.faults.append("lost")
    assert writer.worker.run_once()
    tick(env, BACKOFF[0])
    monkeypatch.setenv("ZRENT_DB_PATH", env.db.db_path)
    monkeypatch.setenv("ZRENT_CALENDAR_WRITE_TRANSPORT", "mock")
    monkeypatch.setenv("ZRENT_FACILITY_SYNC_WORKER", "1")
    assert worker_command([], clock=lambda: env.clock.now) == 0
    [job] = jobs(env)
    assert (job["status"], job["attempts"], job["last_error_code"]) == ("reconciling", 0, "write_identity_missing")
    assert job["write_fingerprint"] and projection(env)["applied_version"] == 0
    assert details(env, made["data"]["bookingId"]).json()["status"] == "confirmed"
    tick(env, BACKOFF[0])
    assert writer.worker.run_once() and len(writer.api.writes) == 1
    assert projection(env)["applied_version"] == 1


def test_reschedule_and_completion_still_commit_with_unavailable_calendar(env, writer):
    first = make_booking(env, "old")
    old_id = first["data"]["bookingId"]
    writer.api.faults.append((403, 0))
    assert writer.worker.run_once() and details(env, old_id).json()["calendarSyncStatus"] == "failed"
    request_id, proof = prepare_reschedule(env, old_id, "change", offer(env, hour=11))
    moved = submit(env, request_id, proof)
    assert moved.status_code == 200 and moved.json()["businessStatus"] == "confirmed"
    successor = moved.json()["data"]["bookingId"]
    assert booking(env, old_id)["status"] == "superseded" and count_allocations(env) == 1
    while writer.worker.run_once():
        pass
    assert read_request(env, request_id)["calendarSyncStatus"] == "synced"
    env.clock.now = datetime.fromisoformat(booking(env, successor)["end_utc"])
    assert env.svc.sweep_completed_facility_bookings() == [successor]
    assert details(env, successor).json()["calendarSyncStatus"] == "pending"
    assert read_request(env, request_id)["calendarSyncStatus"] == "pending"
    assert writer.worker.run_once()
    assert details(env, successor).json()["calendarSyncStatus"] == "synced"
    assert booking(env, successor)["status"] == "completed" and count_allocations(env) == 0


def test_unlinked_request_and_audit_whitelist(env):
    draft_response = env.client.post(
        "/api/requests", json={"action": "facility_booking", "target": {"slotOfferId": offer(env)}},
        headers={**RENTER, "Idempotency-Key": "unlinked"},
    )
    assert draft_response.status_code == 201
    draft = draft_response.json()
    assert draft["calendarSyncStatus"] == "not_applicable"
    with env.db.write_transaction() as conn:
        write_audit_event(
            conn, trace_id="redaction", actor_type="system", event_type="calendar.sync_result", outcome="failed",
            metadata={"durationMs": 5, "attemptCount": True, "facilityId": {"nested": "sensitive"},
                      "resourceId": "raw external URL", "errorCode": "raw-external-error", "message": "private"},
        )
    [audit] = all_rows(env, "audit_events", "trace_id = 'redaction'")
    assert json.loads(audit["metadata_json"]) == {"durationMs": 5}


@pytest.mark.parametrize("change", [
    {"name": "changed"}, {"version": "changed"}, {"supportedInterfaces": []},
    {"supportedInterfaces": [{"protocolBinding": "JSONRPC", "protocolVersion": "1.0", "url": URL + "/changed"}]},
    {"skills": [{"id": "schedule-meeting"}]}, {"defaultInputModes": ["text"]}, {"defaultOutputModes": ["text"]},
    {"securitySchemes": {}}, {"securityRequirements": []}, {"capabilities": {"streaming": True}},
])
def test_r15_pinned_card_mismatch_blocks_queries(env, change):
    env.svc.facility_queries.calendar_map[SOCCER] = SOCCER_CALENDAR_ID
    env.fake.card_edits = change
    error(request_slots(env, "soccer"), 503, "availability_unknown")
    assert env.fake.calls == ["card"]


@pytest.mark.parametrize("mode, expected, calls", [
    ("immediate", 200, ["card", "SendMessage"]),
    ("task", 200, ["card", "SendMessage", "GetTask"]),
    ("failed_task", 503, ["card", "SendMessage", "GetTask"]),
    ("wrong_context", 503, ["card", "SendMessage", "GetTask"]),
    ("cancelled_task", 503, ["card", "SendMessage", "GetTask"]),
    ("timeout", 503, ["card", "SendMessage"]),
])
def test_r15_a2a_modes_stop_at_terminal_and_only_query(env, mode, expected, calls):
    fake = env.fake
    fake.mode = "failed_task" if mode == "cancelled_task" else "immediate" if mode == "timeout" else mode

    async def wire(request):
        if mode == "timeout" and request.method == "POST":
            fake.calls.append("SendMessage")
            raise httpx.ReadTimeout("private upstream failure")
        reply = await fake(request)
        if mode == "cancelled_task" and fake.calls[-1] == "GetTask":
            result = reply.json()
            result["result"]["status"]["state"] = "TASK_STATE_CANCELED"
            return httpx.Response(200, json=result)
        return reply

    env.svc.facility_queries.calendar = CalendarAvailability(URL, READ_TOKEN, transport=httpx.MockTransport(wire), poll_interval=0)
    env.svc.facility_queries.calendar_map[SOCCER] = SOCCER_CALENDAR_ID
    response = request_slots(env, "soccer")
    assert response.status_code == expected
    assert fake.calls == calls
    assert "private upstream failure" not in response.text


def test_read_identity_cannot_write_via_the_calendar_adapter(env, writer):
    assert not hasattr(env.svc.facility_queries.calendar, "upsert_event")
    response = writer.client.post(f"calendars/{SOCCER_CALENDAR_ID}/events",
                                  headers={"Authorization": f"Bearer {READ_TOKEN}"}, json={"id": EVENT_ID})
    assert response.status_code == 403 and writer.api.writes == []
