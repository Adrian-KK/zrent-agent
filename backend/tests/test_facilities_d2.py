import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.business import facility_slots
from app.business.facility_calendar import A2A_TIMEOUT, FORK_VERSION, CalendarAvailability
from app.business.service import CallerContext
from app.config import Settings
from app.db.database import Database
from app.db.facilities import SOCCER_CALENDAR_ID
from app.main import create_app
from app.runtime.conversation import ConversationRuntime
from app.runtime.opencode import Reply
from app.trust.badge import AgentBadgeGate


SOCCER = "soccer-field-1"
NOW = datetime(2026, 12, 4, 13, 59, 30, tzinfo=timezone.utc)
START = "2026-12-04T09:00:00-05:00"
END = "2026-12-04T13:00:00-05:00"
QUERY = {"facilityIds": ["soccer"], "timeMin": START, "timeMax": END, "durationMinutes": 60}
URL = "http://127.0.0.1:8080/a2a"
USER = {"X-ZRent-User-Id": "renter-a"}
OTHER = {"X-ZRent-User-Id": "renter-b"}
SLOTS = "/api/facility-slot-queries"
PRIVATE = "/api/internal/agent/facility-tools/"


class FakeCalendar:
    def __init__(self):
        self.calls = []
        self.data = None
        self.card_edits = {}
        self.mode = "immediate"
        self.query = None
        self.entered = Event()
        self.release = Event()

    async def __call__(self, request):
        assert request.headers["A2A-Version"] == "1.0"
        if request.method == "GET":
            assert request.url.path == "/.well-known/agent-card.json"
            self.calls.append("card")
            return httpx.Response(200, json={
                "name": "zrent-calendar-agent", "version": FORK_VERSION,
                "supportedInterfaces": [{"protocolBinding": "JSONRPC", "protocolVersion": "1.0", "url": URL}],
                "skills": [{"id": "facility_availability"}],
                "capabilities": {"streaming": False, "pushNotifications": False},
                "defaultInputModes": ["application/json"], "defaultOutputModes": ["application/json"],
                "securitySchemes": {"bearer": {"httpAuthSecurityScheme": {"scheme": "bearer"}}},
                "securityRequirements": [{"schemes": {"bearer": {"scopes": []}}}],
                **self.card_edits,
            })
        assert request.method == "POST" and str(request.url) == URL
        rpc = json.loads(request.content)
        method = rpc["method"]
        self.calls.append(method)
        if method == "SendMessage":
            self.query = rpc["params"]["message"]["parts"][0]["data"]
            assert set(self.query) == {
                "queryId", "resourceIds", "timeMin", "timeMax", "durationMinutes", "timezone",
            }
        query_data = self.query
        if self.mode == "timeout":
            await asyncio.sleep(9)
        if self.mode == "blocked":
            self.entered.set()
            await asyncio.to_thread(self.release.wait, 2)
        if self.mode == "error":
            return httpx.Response(500, text="upstream-private-error")
        payload = {
            "queryId": query_data["queryId"], "checkedAt": query_data["timeMin"],
            "results": [
                {"resourceId": resource, "status": "ok", "intervals": [{"startAt": query_data["timeMin"],
                   "endAt": query_data["timeMax"]}]}
                for resource in query_data["resourceIds"]
            ],
        }
        if self.data:
            payload = self.data(payload)
        if self.mode in ("task", "wrong_context", "failed_task"):
            task = {"id": "task", "contextId": "context", "status": {"state": "TASK_STATE_WORKING"}}
            result = {"task": task} if method == "SendMessage" else task
            if method != "SendMessage":
                assert rpc["params"] == {"id": "task"}
                task["status"]["state"] = "TASK_STATE_FAILED" if self.mode == "failed_task" else "TASK_STATE_COMPLETED"
                task["artifacts"] = [{"artifactId": "artifact", "parts": [{"data": payload}]}]
                if self.mode == "wrong_context":
                    task["contextId"] = "another-context"
        else:
            result = {"message": {"role": "ROLE_AGENT", "parts": [{"data": payload}]}}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})


@pytest.fixture
def env(tmp_path):
    clock = SimpleNamespace(now=NOW)
    fake = FakeCalendar()
    calendar = CalendarAvailability(URL, None, transport=httpx.MockTransport(fake), poll_interval=.001)
    settings = Settings(zrent_db_path=str(tmp_path / "d2.db"), zrent_enable_facilities=True,
                        zrent_residence_registry_index=None)
    app = create_app(settings=settings, badge_gate=AgentBadgeGate(),
                     facility_clock=lambda: clock.now, facility_calendar=calendar)
    svc = app.state.zrent_service
    # An in-memory presence marker enables the fake transport without introducing a Calendar ID.
    svc.facility_queries.calendar_map[SOCCER] = object()
    with TestClient(app) as client:
        yield SimpleNamespace(
            app=app, svc=svc, db=svc.db, client=client, fake=fake, clock=clock, calendar=calendar, settings=settings,
        )


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def query(env, body=None, headers=USER):
    return env.client.post(SLOTS, json=body if body is not None else QUERY, headers=headers)


def offers(env, count=4):
    response = query(env)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    items = response.json()["items"]
    assert len(items) == count
    return items


def draft(env, offer, key, headers=USER):
    return env.client.post("/api/requests", headers={**headers, "Idempotency-Key": key}, json={
        "action": "facility_booking", "target": {"slotOfferId": offer},
    })


def run(env, *, user=USER, session="bound-session", msg="message-one"):
    conv = env.client.post("/api/conversations", headers=user, json={"runtimeSessionId": session}).json()
    conversation = conv["conversationId"]
    reply = env.client.post(f"/api/conversations/{conversation}/runs", headers=user, json={
        "clientMessageId": msg, "text": "请准备这个设施预约。",
    }).json()
    agent = {"X-ZRent-Service-Token": env.settings.zrent_service_token, "X-ZRent-Runtime-Session-Id": session}
    return SimpleNamespace(conversation=conversation, id=reply["runId"], agent=agent)


def tool(env, info, name, args, *, step="step-one", call="call-one"):
    return env.client.post(PRIVATE + name, headers=info.agent, json={
        "stepId": step, "toolCallId": call, "runMessageId": "msg_zrent_" + info.id.removeprefix("run_"),
        "arguments": args,
    })


def counts(db):
    with db.read() as conn:
        return tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
            "requests", "operations", "consents", "proof_requests", "facility_slots",
        ))


OFFER_ROW = {
    "offer_id": "offer_schema", "query_id": "fq_schema", "owner_user_id": "renter-a", "facility_id": "soccer",
    "selected_resource_id": SOCCER, "atomic_resource_ids_json": json.dumps([SOCCER]),
    "start_utc": "2026-12-04T14:00:00.000Z", "end_utc": "2026-12-04T15:00:00.000Z",
    "timezone": "America/New_York", "checked_at": "2026-12-04T13:58:00.000Z",
    "expires_at": "2026-12-04T14:00:00.000Z", "quantity": 1, "remaining_snapshot": 1, "rule_version": 1,
}


def insert_offer(conn, override=None, replace_row=False):
    row = {**OFFER_ROW, **(override or {})}
    insert = "INSERT OR REPLACE" if replace_row else "INSERT"
    conn.execute(
        f"{insert} INTO facility_slot_offers ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        tuple(row.values()),
    )


def test_slot_offer_migration_reentry_and_busy_timeout(env):
    with env.db.write_transaction() as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        insert_offer(conn)
    reopened = Database(env.db.db_path)
    with reopened.read() as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("SELECT count(*) FROM facility_slot_offers").fetchone()[0] == 1
        assert conn.execute("SELECT calendar_id FROM facility_resources WHERE resource_id = ?", (SOCCER,)).fetchone()[0] == SOCCER_CALENDAR_ID
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"facility_bookings", "facility_calendar_projections", "facility_exclusive_allocations"} <= tables


@pytest.mark.parametrize("overrides", [
    {"atomic_resource_ids_json": "invalid"}, {"start_utc": "2026-12-04T14:01:00.000Z"},
    {"end_utc": "2026-12-04T15:00:01.000Z"}, {"end_utc": OFFER_ROW["start_utc"]},
    {"timezone": "UTC"}, {"checked_at": "2026-12-04T13:58:00Z"}, {"expires_at": "2026-12-04T14:00:00+00:00"},
    {"expires_at": OFFER_ROW["checked_at"]}, {"quantity": 2}, {"remaining_snapshot": 0},
    {"remaining_snapshot": 1.5}, {"rule_version": 0}, {"rule_version": 2},
    {"selected_resource_id": "unlisted-resource"}, {"facility_id": "basketball"},
])
def test_invalid_offer_constraints(env, overrides):
    with pytest.raises(sqlite3.IntegrityError), env.db.write_transaction() as conn:
        insert_offer(conn, overrides)


def test_offer_uniqueness_and_immutability(env):
    with env.db.write_transaction() as conn:
        insert_offer(conn)
        for mutate in (
            lambda: insert_offer(conn), lambda: insert_offer(conn, {"offer_id": "offer_duplicate"}),
            lambda: insert_offer(conn, {"query_id": "fq_replace"}, replace_row=True),
            lambda: insert_offer(conn, {"offer_id": "offer_replace"}, replace_row=True),
            lambda: conn.execute("UPDATE facility_slot_offers SET quantity = quantity"),
            lambda: conn.execute("DELETE FROM facility_slot_offers"),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                mutate()
        assert conn.execute("SELECT count(*) FROM facility_slot_offers").fetchone()[0] == 1


@pytest.mark.parametrize("change", [
    {"facilityIds": ["soccer", "soccer"]}, {"facilityIds": ["soccer"] * 17},
    {"facilityIds": ["tennis"], "durationMinutes": 120},
    {"facilityIds": ["unknown"]}, {"facilityIds": []}, {"timeMin": END},
    {"timeMax": "2026-12-12T10:00:00-05:00"}, {"durationMinutes": 120}, {"durationMinutes": "60"},
    {"timeMin": "2026-12-04T09:00:00"}, {"timeMin": "2026-12-04T09:00:00-04:00"},
    {"timeMin": "2027-03-14T02:00:00-05:00", "timeMax": "2027-03-14T05:00:00-04:00"},
    {"timeMin": "2026-12-04T07:00:00-05:00", "timeMax": "2026-12-04T08:00:00-05:00"},
    {"preferences": {}}, {"preferences": None}, {"preferences": {"courtMode": "half"}},
    {"userId": "do-not-echo"}, {"url": "do-not-echo"}, {"calendarId": None},
])
def test_strict_slot_query_inputs(env, change):
    response = query(env, {**QUERY, **change})
    error(response, 422, "invalid_input")
    assert "do-not-echo" not in response.text
    assert not env.fake.calls


def test_atomic_resource_expansion_guard(env):
    with env.db.write_transaction() as conn:
        # Synthetic inventory fixtures omit Calendar IDs. D1 requires one for enabled non-seed rows.
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.executemany("""
            INSERT INTO facility_resources (resource_id, facility_id, kind, label, capacity, enabled)
            VALUES (?, 'soccer', 'exclusive', 'fixture', 1, 1)
        """, [(f"extra-resource-{number}",) for number in range(16)])
    error(query(env), 422, "invalid_input")
    assert not env.fake.calls


def add_blackout(env, resource, start, end, suffix, *, facility="soccer"):
    with env.db.write_transaction() as conn:
        conn.execute("""
            INSERT INTO facility_blackouts VALUES (?, ?, ?, ?, ?, 'active', 1, 1, ?, ?)
        """, ("blk_" + suffix, facility, resource, start, end, OFFER_ROW["checked_at"], OFFER_ROW["checked_at"]))


@pytest.mark.parametrize("end", ["2026-12-09T08:00:00-05:00", "2026-12-11T07:00:00-05:00", "2026-12-16T07:00:00-05:00"])
def test_default_gym_calendar_returns_bookable_slots(env, end):
    response = query(env, {"facilityIds": ["gym"], "timeMin": "2026-12-09T07:00:00-05:00",
                           "timeMax": end, "durationMinutes": 60})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["queryStatus"] == "complete"
    assert data["resourceStatuses"] == [{"resourceId": "gym-pool-1", "status": "ok"}]
    assert data["items"][0]["startAt"] == "2026-12-09T07:00:00.000-05:00"
    assert data["items"][0]["endAt"] == "2026-12-09T08:00:00.000-05:00"
    assert data["items"][0]["remaining"] == 15
    assert env.fake.query["resourceIds"] == ["gym-pool-1"]


@pytest.mark.parametrize("utc_suffix", ["Z", "+00:00"])
def test_gym_query_accepts_equivalent_utc_instants(env, utc_suffix):
    body = {"facilityIds": ["gym"], "timeMin": f"2026-12-09T12:00:00{utc_suffix}",
            "timeMax": f"2026-12-09T13:00:00{utc_suffix}", "durationMinutes": 60}
    response = query(env, body)
    assert response.status_code == 200, response.text
    slot, = response.json()["items"]
    assert (slot["facilityId"], slot["resourceId"]) == ("gym", "gym-pool-1")
    assert (slot["startAt"], slot["endAt"]) == (
        "2026-12-09T07:00:00.000-05:00", "2026-12-09T08:00:00.000-05:00",
    )
    invalid = query(env, {**body, "timeMax": "2026-12-09T08:00:00"})
    error(invalid, 422, "invalid_input")
    assert "body.timeMax" in invalid.json()["error"]["message"]
    assert "RFC3339" in invalid.json()["error"]["message"]
    assert invalid.headers["Cache-Control"] == "no-store"


def test_facility_and_creation_openapi_contract(env):
    schema = env.client.get("/openapi.json").json()
    for path in (
        "/api/conversations/{conversation_id}/runs", "/api/requests", "/api/payments", "/api/review-drafts",
        "/api/access/passkeys/options", "/api/access/passkeys", "/api/access/terminal-challenges",
        "/api/bookings/{booking_id}/entry-options",
    ):
        responses = schema["paths"][path]["post"]["responses"]
        assert {"200", "201"} <= responses.keys(), path
    run_responses = schema["paths"]["/api/conversations/{conversation_id}/runs"]["post"]["responses"]
    for status in ("200", "201"):
        assert set(run_responses[status]["content"]) == {"application/json", "text/event-stream"}
    assert set(run_responses["202"]["content"]) == {"application/json"}
    components = schema["components"]["schemas"]
    slot_query = components["FacilitySlotQuery"]["properties"]
    assert "America/New_York" in slot_query["timeMin"]["description"]
    assert "2026-12-09T12:00:00Z" in slot_query["timeMin"]["examples"]
    assert ["gym"] in slot_query["facilityIds"]["examples"]
    assert components["FacilityCatalogItem"]["properties"]["facilityId"]["examples"] == ["gym"]
    assert components["FacilityResource"]["properties"]["resourceId"]["examples"] == ["gym-pool-1"]
    offer = offers(env)[0]
    created = draft(env, offer["slotOfferId"], "openapi-created")
    replay = draft(env, offer["slotOfferId"], "openapi-created")
    assert (created.status_code, replay.status_code) == (201, 200)


def test_gym_distinguishes_no_slots_from_calendar_failure(env, caplog):
    body = {"facilityIds": ["gym"], "timeMin": "2026-12-09T07:00:00-05:00",
            "timeMax": "2026-12-09T08:00:00-05:00", "durationMinutes": 60}
    add_blackout(env, "gym-pool-1", "2026-12-09T12:00:00.000Z", "2026-12-09T13:00:00.000Z",
                 "gym", facility="gym")
    env.fake.data = lambda data: {**data, "results": [{"resourceId": "gym-pool-1", "status": "ok", "intervals": []}]}
    response = query(env, body)
    assert response.status_code == 200
    assert response.json()["queryStatus"] == "complete"
    assert response.json()["items"] == []

    env.fake.mode = "error"
    error(query(env, body), 503, "availability_unknown")
    assert "stage=availability error_type=HTTPStatusError http_status=500" in caplog.text
    assert "upstream-private-error" not in caplog.text and URL not in caplog.text


def test_candidates_future_time_blackouts_expiry_and_requery(env):
    add_blackout(env, None, "2026-12-04T15:00:00.000Z", "2026-12-04T16:00:00.000Z", "whole")
    add_blackout(env, SOCCER, "2026-12-04T16:00:00.000Z", "2026-12-04T17:00:00.000Z", "local")
    first = offers(env, 2)
    assert [item["startAt"][11:16] for item in first] == ["09:00", "12:00"]
    assert first[0]["expiresAt"] == "2026-12-04T09:00:00.000-05:00"
    assert first[1]["expiresAt"] == "2026-12-04T09:01:30.000-05:00"
    second = offers(env, 2)
    assert env.fake.calls == ["card", "SendMessage", "card", "SendMessage"]
    assert {item["slotOfferId"] for item in first}.isdisjoint(item["slotOfferId"] for item in second)
    env.clock.now = NOW + timedelta(seconds=30)
    assert offers(env, 1)[0]["startAt"][11:16] == "12:00"
    with env.db.read() as conn:
        assert conn.execute("SELECT count(DISTINCT query_id) FROM facility_slot_offers").fetchone()[0] == 3
        assert conn.execute("SELECT count(*) FROM facility_slot_offers").fetchone()[0] == 5


def test_seven_day_query_sorted_and_capped(env):
    payload = {**QUERY, "timeMax": "2026-12-11T09:00:00-05:00"}
    response = query(env, payload).json()
    assert response["queryStatus"] == "complete" and response["warningCode"] is None
    assert response["truncated"] and len(response["items"]) == 50
    times = [item["startAt"] for item in response["items"]]
    assert times == sorted(times)
    assert all("09:00" <= point[11:16] <= "20:00" for point in times)
    assert query(env, {**QUERY, "timeMin": "2026-12-04T21:00:00-05:00",
                        "timeMax": "2026-12-04T23:00:00-05:00"}).json()["items"] == []


def test_partial_only_offers_checked_resources(env, monkeypatch):
    original = facility_slots.read_query_plan
    calendar_present = object()

    def with_second_resource(*args):
        plan, bindings = original(*args)
        return (
            (*plan, replace(plan[0], resource_id="secondary-field", atomics=("secondary-field",))),
            (*bindings, replace(bindings[0], resource_id="secondary-field", calendar_id=calendar_present)),
        )

    monkeypatch.setattr(facility_slots, "read_query_plan", with_second_resource)

    def mixed(data):
        for result in data["results"]:
            if result["resourceId"] != SOCCER:
                result["status"] = "unknown"
        data["results"].append({"resourceId": "not-queried", "status": "ok", "intervals": []})
        return data

    env.fake.data = mixed
    result = query(env).json()
    assert result["queryStatus"] == "partial" and result["warningCode"] == "availability_unknown"
    assert result["resourceStatuses"] == [
        {"resourceId": SOCCER, "status": "ok"}, {"resourceId": "secondary-field", "status": "unknown"},
    ]
    assert len(result["items"]) == 4 and all(item["resourceId"] == SOCCER for item in result["items"])


@pytest.mark.parametrize("flaw", ["unmapped", "duplicate", "missing", "time", "range", "status", "card", "upstream", "wrong_query"])
def test_untrusted_calendar_results_fail_closed(env, flaw):
    if flaw == "unmapped":
        env.svc.facility_queries.calendar_map.clear()
    elif flaw == "card":
        env.fake.card_edits = {"version": "unexpected"}
    elif flaw == "upstream":
        env.fake.mode = "error"
    else:
        def change(data):
            result = data["results"][0]
            if flaw == "duplicate":
                data["results"].append(result.copy())
            if flaw == "missing":
                data["results"].clear()
            if flaw == "time":
                result["intervals"][0]["startAt"] = "2026-12-04T14:30:00.000Z"
            if flaw == "range":
                result["intervals"][0]["startAt"] = "2026-12-04T13:00:00.000Z"
            if flaw == "status":
                result["status"] = ["wrong"]
            if flaw == "wrong_query":
                data["queryId"] = "invalid-query-id"
            return data
        env.fake.data = change
    response = query(env)
    error(response, 503, "availability_unknown")
    assert "upstream-private-error" not in response.text and URL not in response.text
    if flaw in {"unmapped", "card"}:
        assert "SendMessage" not in env.fake.calls
    with env.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM facility_slot_offers").fetchone()[0] == 0


@pytest.mark.parametrize("mode,status", [("task", 200), ("wrong_context", 503), ("failed_task", 503)])
def test_task_polling_validates_context_and_stops_at_terminal(env, mode, status):
    env.fake.mode = mode
    assert query(env).status_code == status
    assert env.fake.calls == ["card", "SendMessage", "GetTask"]


def test_single_eight_second_a2a_deadline(env):
    env.fake.mode = "timeout"
    started = time.monotonic()
    error(query(env), 503, "availability_unknown")
    elapsed = time.monotonic() - started
    assert A2A_TIMEOUT == 8 and 7.8 <= elapsed < 10


def test_calendar_disagreement_does_not_override_sqlite_and_audit_is_redacted(env):
    add_blackout(env, SOCCER, "2026-12-04T15:00:00.000Z", "2026-12-04T16:00:00.000Z", "local")
    env.fake.data = lambda data: {
        **data, "results": [{"resourceId": SOCCER, "status": "ok", "intervals": [
            {"startAt": "2026-12-04T15:00:00.000Z", "endAt": "2026-12-04T18:00:00.000Z"},
        ], "ignored": "calendar-payload"}],
    }
    assert [offer["startAt"][11:16] for offer in offers(env, 3)] == ["09:00", "11:00", "12:00"]
    with env.db.read() as conn:
        audit = conn.execute("SELECT * FROM audit_events WHERE event_type='facility.calendar_discrepancy'").fetchall()
        assert len(audit) == 2
        for row in audit:
            assert row["request_id"] is None and row["operation_id"] is None
            assert set(json.loads(row["metadata_json"])) == {"facilityId", "resourceId", "startAt", "endAt", "errorCode"}
            assert all(word not in row["metadata_json"] for word in ("renter", "calendar-payload", "wallet"))


def test_rate_limit_per_authenticated_user_and_window(env):
    env.svc.facility_queries.calendar_map.clear()
    for _ in range(30):
        error(query(env), 503, "availability_unknown")
    result = query(env)
    error(result, 429, "rate_limited")
    assert result.headers["Retry-After"] == "60"
    error(query(env, headers=OTHER), 503, "availability_unknown")
    env.clock.now += timedelta(seconds=60)
    error(query(env), 503, "availability_unknown")


def test_draft_contract_scope_replay_expiry_and_no_inventory(env):
    first, second, *_ = offers(env)
    first_id, second_id = first["slotOfferId"], second["slotOfferId"]
    response = draft(env, first_id, "logical-key")
    assert response.status_code == 201 and response.headers["Cache-Control"] == "no-store"
    record = response.json()
    assert (record["proofStatus"], record["businessStatus"], record["waitReason"], record["nextAction"]) == (
        "not_started", "awaiting_confirmation", "waiting_user", "open_confirm_card",
    )
    assert record["data"]["expiresAt"] == first["startAt"]
    assert set(record["data"]["slot"]) == {
        "facilityId", "resourceId", "resourceIds", "startAt", "endAt", "timezone", "quantity", "ruleVersion",
    }
    assert record["contractVersion"] == "2026-12-03.facilities.v1"
    assert counts(env.db) == (1, 1, 0, 0, 0)
    error(draft(env, first_id, "logical-key", OTHER), 404, "not_found_or_not_owned")
    error(draft(env, "does-not-exist", "missing"), 404, "not_found_or_not_owned")
    error(draft(env, second_id, "logical-key"), 409, "idempotency_conflict")
    with env.db.read() as conn:
        row = conn.execute("SELECT result_json FROM operations WHERE action='facility_booking'").fetchone()
        assert json.loads(row["result_json"]) == record
    env.clock.now += timedelta(seconds=30)
    assert draft(env, first_id, "logical-key").json()["requestId"] == record["requestId"]
    error(draft(env, first_id, "a-new-key"), 410, "slot_offer_expired")
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE facilities SET enabled = 0 WHERE facility_id = 'soccer'")
    error(draft(env, second_id, "disabled"), 409, "slot_conflict")
    status = env.client.get(f"/api/requests/{record['requestId']}", headers=USER)
    assert status.json()["businessStatus"] == "expired"
    assert counts(env.db) == (1, 1, 0, 0, 0)


def test_draft_stays_readable_without_issuer_or_with_inactive_facilities(env):
    _, item, *_ = offers(env)
    record = draft(env, item["slotOfferId"], "draft").json()
    assert record["data"]["expiresAt"] == "2026-12-04T09:29:30.000-05:00"
    path = f"/api/requests/{record['requestId']}"
    error(env.client.post(path + "/consent", headers={**USER, "Idempotency-Key": "consent"},
                          json={"expectedVersion": 1}), 503, "issuer_unavailable")
    for body in [
        {"outcome": "user_cancelled"}, {"outcome": "presentation", "presentation": {"fixture": True}},
    ]:
        error(env.client.post(path + "/presentation", headers={**USER, "Idempotency-Key": "presentation"}, json=body),
              409, "consent_required")
    error(env.client.get(path + "/proof-request", headers=USER), 409, "consent_required")
    error(env.client.get(path, headers=OTHER), 404, "not_found_or_not_owned")
    env.settings.zrent_enable_facilities = False
    assert env.client.get(path, headers=USER).json() == record
    response = env.client.get("/api/requests?type=facility_booking", headers=USER)
    assert response.json()["items"][0]["slot"] == record["data"]["slot"]
    error(query(env), 422, "unsupported_action")
    error(draft(env, item["slotOfferId"], "disabled"), 422, "unsupported_action")
    assert counts(env.db) == (1, 1, 0, 0, 0)


def test_query_authentication_and_safe_draft_validation(env):
    error(query(env, headers={}), 401, "unauthenticated")
    response = env.client.post("/api/requests", headers=USER, json={
        "action": "facility_booking", "target": {"slotOfferId": "offer", "do-not-echo": "private"},
    })
    error(response, 422, "invalid_input")
    assert "do-not-echo" not in response.text
    response = env.client.post("/api/requests", headers={**USER, "Idempotency-Key": "key"}, json={
        "action": "facility_booking", "target": {"slotOfferId": "offer", "do-not-echo": "private"},
    })
    error(response, 422, "invalid_input")
    assert "do-not-echo" not in response.text


def test_runtime_draft_recovers_lost_commit_and_same_intent(env, monkeypatch):
    first, second, *_ = offers(env)
    info = run(env)
    original = env.svc.create_request
    calls = []

    def commit_and_drop(**kwargs):
        calls.append(kwargs["operation_id"])
        original(**kwargs)
        raise ConnectionError

    monkeypatch.setattr(env.svc, "create_request", commit_and_drop)
    tool_name = "create_facility_booking_request"
    response = tool(env, info, tool_name, {"slotOfferId": first["slotOfferId"]})
    assert response.status_code == 200, response.text
    request_id = response.json()["requestId"]
    resumed = tool(env, info, tool_name, {"slotOfferId": first["slotOfferId"]}, step="second", call="call-two")
    assert resumed.json()["requestId"] == request_id and len(calls) == 1
    error(tool(env, info, tool_name, {"slotOfferId": second["slotOfferId"]}, call="call-three"),
          409, "tool_batch_conflict")
    error(tool(env, info, tool_name, {"slotOfferId": second["slotOfferId"]}, step="new-step", call="call-four"),
          409, "idempotency_conflict")
    path = f"/api/internal/agent/operations/{calls[0]}?action=facility_booking"
    op = env.client.get(path, headers=info.agent).json()
    assert op["status"] == "committed" and op["requestId"] == request_id
    error(env.client.get(path, headers=USER), 403, "permission_denied")
    assert counts(env.db) == (1, 1, 0, 0, 0)


def test_runtime_single_replay_then_check_original_operation(env, monkeypatch):
    item = offers(env)[0]
    info = run(env)
    args = {"slotOfferId": item["slotOfferId"]}
    original = env.svc.create_request
    calls = []

    def never_ack(**kwargs):
        calls.append(kwargs)
        raise ConnectionError

    monkeypatch.setattr(env.svc, "create_request", never_ack)
    for call in ("first", "second"):
        response = tool(env, info, "create_facility_booking_request", args, call=call)
        error(response, 503, "operation_outcome_unknown")
        assert response.json()["error"]["nextAction"] == "check_operation"
    assert len(calls) == 2 and calls[0]["operation_id"] == calls[1]["operation_id"]
    assert counts(env.db) == (0, 0, 0, 0, 0)
    controller = ConversationRuntime(env.svc, object())
    caller = CallerContext("renter", "renter-a", "user:renter-a", env.settings.zrent_default_agent_profile_id)
    waiting = controller._finish(caller, info.id, Reply("", (), True))
    assert waiting["errorCode"] == "operation_outcome_unknown"
    assert waiting["result"]["nextAction"] == "check_operation"
    committed = original(**calls[0])[1]
    refreshed = controller.read_run(caller, info.conversation, info.id)
    assert refreshed["runId"] == info.id and refreshed["result"]["cards"][0]["requestId"] == committed.requestId
    assert counts(env.db) == (1, 1, 0, 0, 0)


@pytest.mark.parametrize("fault", ["truncated", "cancelled", "timeout"])
def test_run_recovers_committed_card_without_tool_output(env, fault):
    item = offers(env)[0]
    info = run(env)
    env.settings.zrent_run_timeout_seconds = 2
    backend = SimpleNamespace(interrupt=AsyncMock(), create_session=AsyncMock(), send_message=AsyncMock())
    runtime = ConversationRuntime(env.svc, backend)
    user = CallerContext("renter", "renter-a", "user:renter-a", env.settings.zrent_default_agent_profile_id)
    info.agent["X-ZRent-Runtime-Session-Id"] = runtime.session_id(info.conversation)
    result = []

    async def settle():
        committed = asyncio.Event()

        async def wait_for_reply(*args):
            reply = await asyncio.to_thread(
                tool, env, info, "create_facility_booking_request", {"slotOfferId": item["slotOfferId"]},
            )
            assert reply.status_code == 200, reply.text
            result.append(reply.json())
            committed.set()
            if fault == "truncated":
                return Reply("", (), True)
            await asyncio.Future()

        backend.wait_for_reply = wait_for_reply
        task = runtime.start(user, {"runId": info.id, "conversationId": info.conversation}, "original message")
        if fault == "cancelled":
            await asyncio.wait_for(committed.wait(), timeout=2)
            return await runtime.cancel(user, info.conversation, info.id)
        return await task

    row = asyncio.run(settle())
    assert row["result"]["cards"][0]["requestId"] == result[0]["requestId"]
    assert row["waitReason"] == "waiting_user"
    assert backend.interrupt.await_count == (0 if fault == "truncated" else 1)
    assert counts(env.db) == (1, 1, 0, 0, 0)


def test_run_retry_cap_blocks_third_same_availability_call(env):
    info = run(env)
    env.calendar.timeout = .02
    env.fake.mode = "timeout"
    started = time.monotonic()
    for step in ("one", "two"):
        error(tool(env, info, "find_facility_slots", QUERY, step=step), 503, "availability_unknown")
    error(tool(env, info, "find_facility_slots", QUERY, step="three"), 503, "tool_retry_exhausted")
    assert env.fake.calls.count("SendMessage") == 2 and time.monotonic() - started < 5


def test_run_exclusion_and_other_conversations_are_independent(env):
    info = run(env)
    env.fake.mode = "blocked"
    result = []
    worker = Thread(target=lambda: result.append(tool(env, info, "find_facility_slots", QUERY)))
    worker.start()
    try:
        assert env.fake.entered.wait(2)
        duplicate = env.client.post(f"/api/conversations/{info.conversation}/runs", headers=USER, json={
            "clientMessageId": "message-two", "text": "new",
        })
        error(duplicate, 409, "run_in_progress")
        other = run(env, user=OTHER, session="other-session")
        assert tool(env, other, "list_facilities", {}).status_code == 200
    finally:
        env.fake.release.set()
        worker.join(3)
    assert result[0].status_code == 200


def test_runtime_tool_allowlist_model_projection_and_binding(env):
    info = run(env)
    assert tool(env, info, "list_facilities", {}).status_code == 200
    response = tool(env, info, "find_facility_slots", {**QUERY, "timeMax": "2026-12-05T09:00:00-05:00"})
    assert response.status_code == 200 and len(response.json()["items"]) == 5 and response.json()["truncated"]
    for name in ("consent", "proof_request", "entry", "facility_availability", "cancel_facility_booking",
                 "reschedule_facility_booking"):
        error(tool(env, info, name, {}), 422, "invalid_input")
    error(tool(env, info, "find_facility_slots", {**QUERY, "url": URL}), 422, "invalid_input")
    env.settings.zrent_enable_facilities = False
    error(tool(env, info, "list_facilities", {}), 422, "unsupported_action")


@pytest.mark.parametrize("steps,allowed", [(["a"] * 7, 6), (list("abcde"), 4)])
def test_run_tool_and_model_step_budget(env, steps, allowed):
    info = run(env)
    for index, step in enumerate(steps):
        response = tool(env, info, "list_facilities", {}, step=step, call=f"call-{index}")
        if index < allowed:
            assert response.status_code == 200
        else:
            error(response, 429, "tool_budget_exceeded")
