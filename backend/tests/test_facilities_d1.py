"""D1 migration, catalog and New York time rules without live services."""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest
import tzdata
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.business.contracts import StrictModel
from app.business.facility_contracts import FacilityCatalogResponse, FacilityLocalTimestamp
from app.business.facility_time import (
    business_day_bounds,
    iter_open_intervals,
    new_york_text,
    parse_facility_time,
    utc_text,
)
from app.config import Settings
from app.db.database import SCHEMA_SQL, Database
from app.db.facilities import SOCCER_CALENDAR_ID
from app.main import create_app
from app.trust.badge import AgentBadgeGate


RUNTIME_CLOCK = datetime(2026, 12, 4, 2, tzinfo=timezone.utc)
STAMP = "2026-12-03T00:00:00.000Z"
RENTER = {"X-ZRent-User-Id": "d1-test-renter"}
FACILITY_TABLES = {
    "facilities", "facility_rule_versions", "facility_resources",
    "facility_resource_members", "facility_slots", "facility_blackouts",
}
MIGRATED_COLUMNS = {
    "consents": {"target_digest"},
    "proof_requests": {"registry_subindex", "binding_digest", "attempt_operation_id", "attempt_request_version"},
    "operations": {"result_json", "updated_at"},
    "occupancies": {"revoked_at"},
}


def make_app(tmp_path, *, enabled=True, entry=False, badge_mode="active"):
    return create_app(
        settings=Settings(
            _env_file=None,
            zrent_db_path=str(tmp_path / "test.db"),
            zrent_enable_facilities=enabled,
            zrent_enable_site_access=entry,
            zrent_agent_badge_mode=badge_mode,
        ),
        badge_gate=AgentBadgeGate(mode=badge_mode),
        facility_clock=lambda: RUNTIME_CLOCK,
    )


@pytest.fixture
def client(tmp_path):
    return TestClient(make_app(tmp_path))


def assert_d1_schema(db):
    with db.read() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        assert FACILITY_TABLES <= {row[0] for row in tables}
        for table, expected in MIGRATED_COLUMNS.items():
            assert expected <= {column["name"] for column in conn.execute(f"PRAGMA table_info({table})")}
        index = conn.execute("PRAGMA index_info(idx_operations_status_updated)").fetchall()
        assert [column["name"] for column in index] == ["status", "updated_at"]


def test_empty_database_migrates_seeds_and_enforces_foreign_keys(tmp_path):
    db = Database(str(tmp_path / "empty.db"))
    assert_d1_schema(db)
    with db.write_transaction() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        facility = conn.execute("SELECT facility_id, current_rule_version FROM facilities WHERE facility_id = 'soccer'").fetchone()
        assert tuple(facility) == ("soccer", 1)
        seed = conn.execute("SELECT resource_id, capacity, calendar_id FROM facility_resources WHERE facility_id = 'soccer'").fetchone()
        assert tuple(seed) == ("soccer-field-1", 1, SOCCER_CALENDAR_ID)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        with db.write_transaction() as conn:
            conn.execute("UPDATE facilities SET current_rule_version = 2 WHERE facility_id = 'soccer'")
    with db.read() as conn:
        assert conn.execute("SELECT current_rule_version FROM facilities WHERE facility_id = 'soccer'").fetchone()[0] == 1


def test_legacy_database_migration_preserves_data_and_is_reentrant(tmp_path):
    path = tmp_path / "legacy.db"
    legacy_schema = SCHEMA_SQL.replace("    registry_subindex INTEGER NOT NULL DEFAULT 0,\n", "")
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(legacy_schema)
        conn.executescript("""
            INSERT INTO requests (
                request_id, user_id, agent_profile_id, action, target_json, policy_snapshot_json,
                proof_status, business_status, wait_reason, next_action, expires_at, created_at, updated_at
            ) VALUES ('legacy', 'renter', 'agent', 'income_precheck', '{"roomId":"B02"}', '{}',
                      'verified', 'completed', 'none', 'none', '2026-12-30', '2026-12-01', '2026-12-02');
            INSERT INTO consents VALUES ('consent', 'legacy', 'renter', 'income_precheck', 1, NULL,
                                         '2026-12-01', '2026-12-30');
            INSERT INTO proof_requests VALUES ('proof', 'legacy', 'legacy-challenge', 1, 'Income',
                                               '{}', 'testnet', NULL, NULL, '2026-12-30', '2026-12-02', '2026-12-01');
            INSERT INTO operations VALUES ('renter', 'income_precheck', 'operation', 'hash', 'request',
                                           'legacy', 'completed', '2026-12-01');
            INSERT INTO leases VALUES ('lease', 'zrent-harbor', 'renter', 'B02', 'fixture-holder',
                                       'active', '2020-01-01', '2100-01-01');
            INSERT INTO occupancies VALUES ('occupancy', 'lease', 1, '2026-12-01');
            INSERT INTO credential_issues VALUES ('issue', 'occupancy', 'fixture-holder', 'issued', '2026-12-01');
        """)

    for _ in range(2):
        db = Database(str(path))
        assert_d1_schema(db)
        with db.read() as conn:
            saved = conn.execute("SELECT target_json, proof_status FROM requests").fetchone()
            assert tuple(saved) == ('{"roomId":"B02"}', "verified")
            assert conn.execute("SELECT target_digest FROM consents").fetchone()[0] is None
            proof = conn.execute("""
                SELECT registry_subindex, binding_digest, attempt_operation_id, attempt_request_version,
                       consumed_at FROM proof_requests
            """).fetchone()
            assert tuple(proof) == (0, None, None, None, "2026-12-02")
            assert tuple(conn.execute("SELECT status, result_json, updated_at FROM operations").fetchone()) == (
                "completed", None, None,
            )
            assert tuple(conn.execute("SELECT version, revoked_at FROM occupancies").fetchone()) == (1, None)
            assert conn.execute("SELECT status FROM credential_issues").fetchone()[0] == "issued"
            for table, count in (("facilities", 6), ("facility_rule_versions", 6), ("facility_resources", 12)):
                assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == count

    with db.write_transaction() as conn:
        for bad_version in (0, -1, 1.5):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE proof_requests SET attempt_request_version = ?", (bad_version,))
        conn.execute("UPDATE proof_requests SET attempt_request_version = 1")
        for status in ("in_progress", "retryable", "committed"):
            conn.execute("""
                INSERT INTO operations (principal, action, operation_id, payload_hash, resource_kind,
                                        resource_id, status, created_at, result_json, updated_at)
                VALUES ('renter', 'facility_booking', ?, 'hash', 'request', 'fixture', ?, ?, '{}', ?)
            """, (status, status, STAMP, STAMP))

    client = TestClient(create_app(settings=Settings(_env_file=None, zrent_db_path=str(path))))
    headers = {"X-ZRent-User-Id": "renter"}
    # Pre-receipt issuances remain intact in storage and cannot trigger duplicate registration.
    status = client.get("/api/me/residency", headers=headers).json()
    assert status["credentialStatus"] == "pending_issuance" and status["issuanceStage"] == "record_unverified"
    assert client.post("/api/me/residency/issue", headers=headers, json={}).json() == status
    with db.write_transaction() as conn:
        conn.execute("UPDATE credential_issues SET status = 'revoked'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE occupancies SET revoked_at = '2026-12-03T00:00:00Z'")
        conn.execute("UPDATE occupancies SET revoked_at = ?", (STAMP,))
    assert client.get("/api/me/residency", headers=headers).json()["credentialStatus"] == "revoked"


def disable_basketball_with_private_calendars(db):
    with db.write_transaction() as conn:
        conn.execute("UPDATE facilities SET enabled = 0 WHERE facility_id = 'basketball'")
        conn.executemany("""
            UPDATE facility_resources SET calendar_id = ? WHERE resource_id = ?
        """, [
            ("private-fixture-calendar-right", "basketball-1-right"),
            ("private-fixture-calendar-left", "basketball-1-left"),
        ])


def test_facility_constraints_reject_invalid_rules_members_slots_and_blackouts(client):
    db = client.app.state.zrent_service.db
    disable_basketball_with_private_calendars(db)
    with db.write_transaction() as conn:
        invalid_writes = [
            "UPDATE facility_rule_versions SET allowed_durations_json = '[120]' WHERE facility_id = 'soccer'",
            "DELETE FROM facility_rule_versions WHERE facility_id = 'soccer'",
            "INSERT OR REPLACE INTO facility_rule_versions SELECT * FROM facility_rule_versions",
            "INSERT INTO facility_rule_versions SELECT 'soccer', 2, 'malformed', '[60]', '{}', created_at, created_at "
            "FROM facility_rule_versions WHERE facility_id = 'soccer'",
            "INSERT INTO facility_resources VALUES ('extra', 'soccer', 'exclusive', 'extra', NULL, 2, 1)",
            "UPDATE facility_resources SET calendar_id = 'private-fixture-calendar-left' WHERE resource_id = 'soccer-field-1'",
            "UPDATE facility_resources SET kind = 'capacity' WHERE resource_id = 'basketball-1-left'",
            "UPDATE facility_resource_members SET composite_id = 'basketball-1-right' WHERE member_id = 'basketball-1-left'",
            "INSERT INTO facility_resource_members VALUES ('basketball', 'basketball-full-1', 'soccer-field-1')",
            "INSERT INTO facility_slots VALUES ('basketball-full-1', '2026-12-04T05:00:00.000Z', "
            "'2026-12-04T06:00:00.000Z', 'America/New_York')",
            "INSERT INTO facility_slots VALUES ('soccer-field-1', '2026-12-04T05:30:00.000Z', "
            "'2026-12-04T06:30:00.000Z', 'America/New_York')",
            "INSERT INTO facility_slots VALUES ('soccer-field-1', '2026-12-04T05:00:00.000Z', "
            "'2026-12-04T07:00:00.000Z', 'America/New_York')",
        ]
        for sql in invalid_writes:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
        conn.execute("""
            INSERT INTO facility_blackouts VALUES (
                'one', 'soccer', NULL, '2026-12-04T05:00:00.000Z', '2026-12-04T06:00:00.000Z',
                'active', 1, 1, ?, ?
            )
        """, (STAMP, STAMP))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            conn.execute("""
                INSERT INTO facility_blackouts
                SELECT 'two', facility_id, resource_id, start_utc, end_utc, status,
                       version, rule_version, created_at, updated_at FROM facility_blackouts
            """)
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute("UPDATE facility_blackouts SET resource_id = 'basketball-1-left'")


def test_soccer_seed_matches_public_contract_and_default_new_york_date(client):
    response = client.get("/api/facilities", headers=RENTER)
    assert response.status_code == 200
    body = response.json()
    body["items"] = [item for item in body["items"] if item["facilityId"] == "soccer"]
    assert body == {
        "ok": True, "contractVersion": "2026-12-03.facilities.v1", "date": "2026-12-03", "items": [{
            "facilityId": "soccer", "label": "足球场", "timezone": "America/New_York", "ruleVersion": 1,
            "openingWindows": [{"startLocal": "09:00", "endLocal": "21:00"}],
            "durationMinutes": [60],
            "resources": [{
                "resourceId": "soccer-field-1", "kind": "exclusive", "capacity": 1,
                "memberResourceIds": [], "enabled": True,
            }],
            "enabled": True, "blackouts": [],
        }],
    }
    assert "cache-control" not in response.headers


def test_catalog_filters_facilities_but_returns_their_full_sorted_resources(client):
    disable_basketball_with_private_calendars(client.app.state.zrent_service.db)
    body = client.get("/api/facilities?type=exclusive&date=2026-12-04", headers=RENTER).json()
    assert body["date"] == "2026-12-04"
    assert [item["facilityId"] for item in body["items"]] == ["basketball", "board_game_room", "soccer", "tennis"]
    basketball = body["items"][0]
    assert not basketball["enabled"]
    assert [resource["resourceId"] for resource in basketball["resources"]] == [
        "basketball-1-left", "basketball-1-right", "basketball-2-left", "basketball-2-right",
        "basketball-full-1", "basketball-full-2",
    ]
    assert basketball["resources"][4]["memberResourceIds"] == ["basketball-1-left", "basketball-1-right"]
    assert basketball["resources"][5]["memberResourceIds"] == ["basketball-2-left", "basketball-2-right"]
    assert all(not resource["enabled"] for resource in basketball["resources"])
    capacity = client.get("/api/facilities?type=capacity", headers=RENTER).json()["items"]
    assert [item["facilityId"] for item in capacity] == ["gym", "pool"]
    only_composite = client.get("/api/facilities?type=composite", headers=RENTER)
    assert only_composite.json()["items"] == [basketball]
    assert "calendarId" not in only_composite.text
    assert "calendar_id" not in only_composite.text
    assert "private-fixture-calendar" not in only_composite.text
    basketball["resources"][0]["calendarId"] = "unexpected"
    with pytest.raises(ValidationError, match="extra_forbidden"):
        FacilityCatalogResponse.model_validate(body)


def test_catalog_blackouts_select_active_intervals_overlapping_new_york_day(client):
    db = client.app.state.zrent_service.db
    with db.write_transaction() as conn:
        conn.executemany("""
            INSERT INTO facility_blackouts VALUES (?, 'soccer', ?, ?, ?, ?, 1, 1, ?, ?)
        """, [
            ("before", None, "2027-11-07T03:00:00.000Z", "2027-11-07T04:00:00.000Z", "active", STAMP, STAMP),
            ("overlap", None, "2027-11-07T03:00:00.000Z", "2027-11-07T05:00:00.000Z", "active", STAMP, STAMP),
            ("repeat", "soccer-field-1", "2027-11-07T05:00:00.000Z", "2027-11-07T06:00:00.000Z",
             "active", STAMP, STAMP),
            ("lifted", None, "2027-11-07T07:00:00.000Z", "2027-11-07T08:00:00.000Z", "lifted", STAMP, STAMP),
            ("after", None, "2027-11-08T05:00:00.000Z", "2027-11-08T06:00:00.000Z", "active", STAMP, STAMP),
        ])
    items = client.get("/api/facilities?date=2027-11-07", headers=RENTER).json()["items"]
    item = next(item for item in items if item["facilityId"] == "soccer")
    assert item["blackouts"] == [
        {"resourceId": None, "startAt": "2027-11-06T23:00:00.000-04:00", "endAt": "2027-11-07T01:00:00.000-04:00"},
        {"resourceId": "soccer-field-1", "startAt": "2027-11-07T01:00:00.000-04:00",
         "endAt": "2027-11-07T01:00:00.000-05:00"},
    ]


@pytest.mark.parametrize("query", [
    "type=unknown-value", "date=2026-02-29", "date=2026-1-1", "date=2026-12-04T00:00:00-05:00",
    "arbitrary-key=arbitrary-value", "type=exclusive&type=exclusive", "date=2026-12-04&date=2026-12-04",
])
def test_catalog_rejects_invalid_query_with_safe_error(client, query):
    response = client.get(f"/api/facilities?{query}", headers=RENTER)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_input"
    assert set(error) == {"code", "retryable", "nextAction", "message"}
    assert "arbitrary-key" not in response.text
    assert "arbitrary-value" not in response.text
    assert "unknown-value" not in response.text


def test_catalog_requires_authentication_and_rejects_get_body(client):
    assert client.get("/api/facilities").json()["error"]["code"] == "unauthenticated"
    response = client.request("GET", "/api/facilities", headers=RENTER, json={"unexpected": "ignored-value"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"
    assert "ignored-value" not in response.text


@pytest.mark.parametrize(("badge_mode", "status", "code"), [
    ("active", 200, None),
    ("revoked", 403, "agent_untrusted"),
    ("card_hash_mismatch", 403, "agent_untrusted"),
    ("registry_unavailable", 503, "registry_unavailable"),
])
def test_runtime_catalog_requires_binding_and_checks_badge(tmp_path, badge_mode, status, code):
    app = make_app(tmp_path, badge_mode=badge_mode)
    client = TestClient(app)
    service = app.state.zrent_service
    with service.db.write_transaction() as conn:
        conn.execute("""
            INSERT INTO conversations
                (conversation_id, user_id, runtime_session_id, agent_profile_id, status, created_at)
            VALUES ('test-conversation', 'renter', 'test-session', ?, 'active', ?)
        """, (service.settings.zrent_default_agent_profile_id, STAMP))
    headers = {"X-ZRent-Service-Token": service.settings.zrent_service_token}
    assert client.get("/api/facilities", headers=headers).status_code == 401
    headers["X-ZRent-Runtime-Session-Id"] = "test-session"
    response = client.get("/api/facilities", headers=headers)
    assert response.status_code == status
    if code:
        assert response.json()["error"]["code"] == code
        assert client.get("/api/facilities", headers=RENTER).status_code == 200
    else:
        assert any(item["facilityId"] == "soccer" for item in response.json()["items"])


@pytest.mark.parametrize("enabled", [False, True])
def test_feature_switches_gate_catalog_and_keep_entry_unavailable(tmp_path, enabled):
    defaults = Settings(_env_file=None)
    assert defaults.zrent_enable_facilities is defaults.zrent_enable_site_access is False
    client = TestClient(make_app(tmp_path, enabled=enabled, entry=True))
    health = client.get("/health").json()
    assert health["facilitiesEnabled"] is enabled
    assert health["siteAccessEnabled"] is False
    if not enabled:
        response = client.get("/api/facilities?type=unknown", headers=RENTER)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "unsupported_action"
    entry = client.post("/api/access/passkeys/options", headers=RENTER, json={})
    assert entry.status_code == 422
    assert entry.json()["error"]["code"] == "unsupported_action"


def test_dst_spring_forward_slots_follow_real_hours():
    assert tzdata.__version__ == "2026.2"
    assert tzdata.IANA_VERSION == "2026b"
    start = parse_facility_time("2027-03-14T01:00:00-05:00")
    three = parse_facility_time("2027-03-14T03:00:00-04:00")
    four = parse_facility_time("2027-03-14T04:00:00-04:00")
    kwargs = {"now": RUNTIME_CLOCK, "opening_windows": [(1, 4)]}
    assert utc_text(start) == "2027-03-14T06:00:00.000Z"
    assert list(iter_open_intervals(start, four, 60, **kwargs)) == [(start, three), (three, four)]
    assert list(iter_open_intervals(start, four, 120, **kwargs)) == [(start, four)]
    assert utc_text(three) == "2027-03-14T07:00:00.000Z"
    assert new_york_text(three) == "2027-03-14T03:00:00.000-04:00"
    assert business_day_bounds(start.date())[1] - business_day_bounds(start.date())[0] == timedelta(hours=23)


def test_dst_fall_back_hours_have_distinct_utc_slot_keys(client):
    first = parse_facility_time("2027-11-07T01:00:00-04:00")
    second = parse_facility_time("2027-11-07T01:00:00-05:00")
    end = parse_facility_time("2027-11-07T02:00:00-05:00")
    assert utc_text(first) == "2027-11-07T05:00:00.000Z"
    assert utc_text(second) == "2027-11-07T06:00:00.000Z"
    slots = list(iter_open_intervals(first, end, 60, now=RUNTIME_CLOCK, opening_windows=[(1, 2)]))
    assert slots == [(first, second), (second, end)]
    db = client.app.state.zrent_service.db
    with db.write_transaction() as conn:
        conn.executemany("""
            INSERT INTO facility_slots VALUES ('soccer-field-1', ?, ?, 'America/New_York')
        """, [(utc_text(start), utc_text(stop)) for start, stop in slots])
        assert conn.execute("SELECT count(*) FROM facility_slots").fetchone()[0] == 2


class TimeBoundary(StrictModel):
    startAt: FacilityLocalTimestamp


@pytest.mark.parametrize("value", [
    "2027-03-14T02:00:00-05:00", "2027-03-14T02:00:00-04:00", "2027-03-14T01:00:00-04:00",
    "2027-11-07T01:00:00", "2027-11-07T01:00:00-04:60",
])
def test_invalid_timestamps_map_to_422_at_a_typed_http_boundary(client, value):
    # D1 only exposes a date query. Exercise the shared timestamp type on an in-process probe.
    @client.app.post("/test/time")
    def validate_time(body: TimeBoundary):
        return {"startAt": utc_text(body.startAt)}

    response = client.post("/test/time", json={"startAt": value})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"
    assert value not in response.text


def test_open_intervals_respect_midnight_closing_blackouts_and_current_time():
    start, midnight, one, two = [
        parse_facility_time(value) for value in (
            "2026-12-03T23:00:00-05:00", "2026-12-04T00:00:00-05:00",
            "2026-12-04T01:00:00-05:00", "2026-12-04T02:00:00-05:00",
        )
    ]
    windows = [(0, 1), (23, 24)]
    assert list(iter_open_intervals(start, two, 120, now=RUNTIME_CLOCK, opening_windows=windows)) == [(start, one)]
    assert list(iter_open_intervals(start, two, 60, now=start, opening_windows=windows)) == [(midnight, one)]
    assert list(iter_open_intervals(
        start, two, 120, now=RUNTIME_CLOCK, opening_windows=windows, blackouts=[(midnight, one)],
    )) == []
    assert list(iter_open_intervals(
        start, two, 60, now=RUNTIME_CLOCK, opening_windows=windows, blackouts=[(midnight, one)],
    )) == [(start, midnight)]
