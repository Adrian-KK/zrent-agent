import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.business import service as business_service
from app.business.facility_calendar import CalendarAvailability
from app.business.facility_capacity import (
    CapacityConflict, CapacityConsistencyError, claim_capacity_slot, ensure_facility_slot, release_capacity_slot,
)
from app.business.facility_time import utc_text
from app.config import Settings
from app.db.database import Database
from app.db.facilities import SOCCER_CALENDAR_ID
from app.issuer import record_residence
from app.issuer.residence_status import ResidenceStatus
from app.main import create_app
from app.runtime import facility_tools
from app.trust.badge import AgentBadgeGate
from app.zk.verifier import VerifierUnavailableError
from test_facilities_d2 import NOW, SOCCER, URL, FakeCalendar, draft, error, query, run, tool
from test_parking_reviews import (
    COMMUNITY, DRAFT, HOLDER_KEY, OTHER, REGISTRY, RENTER, SUBINDEX, ZONES, ControlledVerifier, seed_residence,
)


TABLES = (
    "facility_bookings", "facility_booking_residence_links", "facility_booking_user_slots",
    "facility_exclusive_allocations", "facility_capacity_slots", "facility_capacity_allocations",
    "facility_calendar_projections", "facility_calendar_sync_jobs", "facility_calendar_sync_links",
)
START_UTC = "2026-12-04T15:00:00.000Z"
END_UTC = "2026-12-04T16:00:00.000Z"
OTHER_HOLDER = "cd" * 32
RECEIPT_KEYS = {
    "receiptId", "result", "ruleVersion", "verifiedAt", "registryIndex", "registrySubindex",
    "credentialType", "network",
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr(business_service, "_utc_now", lambda: clock.now)
    monkeypatch.setattr(facility_tools, "_utc_now", lambda: clock.now)

    class IssuanceClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz)

    monkeypatch.setattr(record_residence, "datetime", IssuanceClock)
    fake = FakeCalendar()
    calendar = CalendarAvailability(URL, None, transport=httpx.MockTransport(fake))
    settings = Settings(
        _env_file=None, zrent_db_path=str(tmp_path / "d3.sqlite"), zrent_enable_facilities=True,
        zrent_facility_calendar_map="", zrent_concordium_network="testnet",
        zrent_residence_registry_index=REGISTRY, zrent_residence_registry_subindex=SUBINDEX,
    )
    verifier = ControlledVerifier()

    def make_app():
        app = create_app(
            settings=settings, facility_clock=lambda: clock.now, facility_calendar=calendar,
            verifier=verifier, badge_gate=AgentBadgeGate(),
        )
        # These suites exercise booking and proof state machines with synthetic
        # credentials; F1 separately tests the read-only Concordium transport.
        app.state.zrent_service.residence_status.read = (
            lambda issue, *, now: ResidenceStatus("active", now, "chain")
        )
        return app

    app = make_app()
    svc = app.state.zrent_service
    svc.facility_queries.calendar_map[SOCCER] = object()
    with TestClient(app) as client:
        seed_residence(client, room_id="B02", holder_key=HOLDER_KEY, suffix="a")
        yield SimpleNamespace(
            client=client, svc=svc, db=svc.db, settings=settings, clock=clock,
            verifier=verifier, fake=fake, make_app=make_app,
        )


def seed_other(env):
    seed_residence(env.client, room_id="C03", holder_key=OTHER_HOLDER, suffix="b")
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE leases SET user_id = ? WHERE lease_id = 'lease-b'", (OTHER["X-ZRent-User-Id"],))


def offer(env, user=RENTER, hour=10):
    response = query(env, headers=user)
    assert response.status_code == 200, response.text
    return next(item["slotOfferId"] for item in response.json()["items"]
                if datetime.fromisoformat(item["startAt"]).hour == hour)


def make_draft(env, key="draft", user=RENTER, hour=10):
    response = draft(env, offer(env, user, hour), key, user)
    assert response.status_code == 201, response.text
    return response.json()["requestId"]


def path(request_id, endpoint=""):
    return f"/api/requests/{request_id}" + (f"/{endpoint}" if endpoint else "")


def consent(env, request_id, *, user=RENTER, key="consent", body=None):
    return env.client.post(
        path(request_id, "consent"), headers={**user, "Idempotency-Key": key},
        json={"expectedVersion": 1} if body is None else body,
    )


def proof_request(env, request_id, user=RENTER):
    response = env.client.get(path(request_id, "proof-request"), headers=user)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def authorize(env, *, user=RENTER, suffix="a"):
    request_id = make_draft(env, "draft-" + suffix, user)
    response = consent(env, request_id, user=user, key="consent-" + suffix)
    assert response.status_code == 200, response.text
    proof = proof_request(env, request_id, user)
    return request_id, wallet(env, proof, user=user)


def wallet(env, proof, *, user=RENTER):
    def use_holder(_response, statement):
        statement["id"] = statement["id"].rsplit("/", 1)[0] + "/" + OTHER_HOLDER

    return env.verifier.wallet_presentation(proof, alteration=use_holder if user == OTHER else None)


def submit(env, request_id, presentation=None, *, user=RENTER, key="submit", outcome="presentation"):
    headers = dict(user)
    if key is not None:
        headers["Idempotency-Key"] = key
    body = {"outcome": outcome}
    if presentation is not None:
        body["presentation"] = presentation
    return env.client.post(path(request_id, "presentation"), headers=headers, json=body)


def read_request(env, request_id, user=RENTER):
    response = env.client.get(path(request_id), headers=user)
    assert response.status_code == 200, response.text
    return response.json()


def row(env, table, *, where="1", args=()):
    with env.db.read() as conn:
        result = conn.execute(f"SELECT * FROM {table} WHERE {where}", args).fetchone()
        assert result is not None
        return dict(result)


def count(env, table):
    with env.db.read() as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def by_request(env, table, request_id):
    return row(env, table, where="request_id = ?", args=(request_id,))


def check_result(response, proof_status, business_status, *, code=200, version=4):
    assert response.status_code == code, response.text
    record = response.json()
    assert (record["proofStatus"], record["businessStatus"], record["version"]) == (
        proof_status, business_status, version,
    )
    return record


@pytest.mark.parametrize("legacy", [False, True])
def test_all_nine_tables_migrate_and_reopen(env, legacy):
    if legacy:
        req = make_draft(env)
        with env.db.write_transaction() as conn:
            conn.execute("UPDATE requests SET policy_snapshot_json = ? WHERE request_id = ?",
                         (json.dumps({"scope": "facility_booking", "ruleVersion": 1}), req))
            for table in reversed(TABLES):
                conn.execute(f"DROP TABLE {table}")
    for _ in range(2):
        reopened = Database(env.db.db_path)
        with reopened.read() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            assert set(TABLES) <= tables
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("SELECT calendar_id FROM facility_resources WHERE resource_id = ?", (SOCCER,)).fetchone()[0] == SOCCER_CALENDAR_ID
            if legacy:
                assert conn.execute("SELECT 1 FROM requests WHERE request_id = ?", (req,)).fetchone()
            assert conn.execute("SELECT count(*) FROM facility_bookings").fetchone()[0] == 0
    if legacy:
        assert read_request(env, req)["businessStatus"] == "awaiting_confirmation"
        error(consent(env, req), 503, "issuer_unavailable")


@pytest.mark.parametrize("hour,seconds", [(10, 600), (9, 30)])
def test_consent_binds_exact_policy_target_challenge_and_ttl(env, hour, seconds):
    req = make_draft(env, hour=hour)
    error(consent(env, req, key="bad-version", body={"expectedVersion": 2}), 409, "stale_version")
    error(consent(env, req, key="bad-content", body={"expectedVersion": 1, "confirmedContentVersion": 1}),
          422, "invalid_input")
    info = run(env, user=RENTER)
    error(consent(env, req, user=info.agent), 403, "permission_denied")
    first = check_result(consent(env, req, body={"expectedVersion": 1, "confirmedContentVersion": None}),
                         "awaiting_proof", "awaiting_proof", version=2)
    assert (first["waitReason"], first["nextAction"]) == ("waiting_wallet", "open_wallet")
    assert consent(env, req).json() == first
    error(consent(env, req, key="again"), 409, "stale_version")
    proof = proof_request(env, req)
    c = by_request(env, "consents", req)
    p = by_request(env, "proof_requests", req)
    target = json.loads(by_request(env, "requests", req)["target_json"])
    payload = {"action": "facility_booking", "target": target}
    encode = lambda obj: hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert c["target_digest"] == encode(payload)
    assert p["binding_digest"] == encode({
        **payload, "userId": RENTER["X-ZRent-User-Id"], "requestId": req, "consentId": c["consent_id"],
        "confirmedVersion": 1, "ruleVersion": 1, "expectedCredentialPolicy": {
            key: proof[key] for key in ("registryIndex", "registrySubindex", "credentialType", "network", "statement")
        }, "challenge": proof["challenge"],
    })
    assert proof["statement"] == {"type": "AttributeInSet", "attributeTag": "buildingId", "set": COMMUNITY}
    assert len(proof["challenge"]) == 64 and bytes.fromhex(proof["challenge"])
    assert (c["purpose"], c["target_version"], c["content_version"]) == ("facility_booking", 1, None)
    assert datetime.fromisoformat(c["expires_at"]) == datetime.fromisoformat(proof["expiresAt"]) == (
        NOW + timedelta(seconds=seconds)
    )
    assert count(env, "consents") == count(env, "proof_requests") == 1


def test_consent_requires_configured_issuer_and_current_residence(env):
    req = make_draft(env, user=OTHER)
    error(consent(env, req, user=OTHER), 422, "residence_required")
    env.settings.zrent_residence_registry_index = None
    missing = make_draft(env, key="without-issuer", user=OTHER)
    response = consent(env, missing, user=OTHER)
    error(response, 503, "issuer_unavailable")
    assert response.json()["error"]["retryable"] is True
    assert read_request(env, missing, OTHER)["version"] == 1
    assert count(env, "consents") == count(env, "proof_requests") == 0


def test_proof_request_is_owner_only_and_read_only(env):
    req = make_draft(env)
    error(env.client.get(path(req, "proof-request"), headers=RENTER), 409, "consent_required")
    assert consent(env, req).status_code == 200
    original = proof_request(env, req)
    assert (original["registryIndex"], original["registrySubindex"], original["credentialType"], original["network"]) == (
        REGISTRY, SUBINDEX, "Residence", "testnet",
    )
    assert original["proofRequestId"] == by_request(env, "proof_requests", req)["proof_request_id"]
    error(env.client.get(path(req, "proof-request"), headers=OTHER), 404, "not_found_or_not_owned")
    env.clock.now += timedelta(seconds=1)
    assert proof_request(env, req) == original
    assert submit(env, req, wallet(env, original), key=None).status_code == 200
    error(env.client.get(path(req, "proof-request"), headers=RENTER), 409, "challenge_already_consumed")
    assert count(env, "proof_requests") == 1


def test_confirmed_booking_commits_all_rows_and_hides_private_material(env):
    assert count(env, "review_drafts") == count(env, "reviews") == 0
    req, presentation = authorize(env)
    calls = list(env.fake.calls)
    record = check_result(submit(env, req, presentation), "verified", "confirmed")
    assert count(env, "review_drafts") == count(env, "reviews") == 0
    assert (record["calendarSyncStatus"], record["waitReason"], record["nextAction"]) == ("pending", "none", "none")
    assert env.fake.calls == calls
    book = by_request(env, "facility_bookings", req)
    booking_id = book["booking_id"]
    assert (book["status"], book["version"], book["rule_version"], book["quantity"]) == ("confirmed", 1, 1, 1)
    assert (book["start_utc"], book["end_utc"], book["selected_resource_id"]) == (START_UTC, END_UTC, SOCCER)
    assert book["user_id"] == RENTER["X-ZRent-User-Id"] and book["supersedes_booking_id"] is None
    assert json.loads(book["atomic_resource_ids_json"]) == [SOCCER]
    assert (record["data"]["bookingId"], record["data"]["bookingVersion"]) == (booking_id, 1)
    binding = row(env, "facility_booking_residence_links")
    assert (binding["booking_id"], binding["issue_id"], binding["occupancy_id"]) == (booking_id, "issue-a", "occ-a")
    allocation = row(env, "facility_exclusive_allocations")
    assert (allocation["booking_id"], allocation["resource_id"], allocation["slot_start_utc"]) == (
        booking_id, SOCCER, START_UTC,
    )
    user_slot = row(env, "facility_booking_user_slots")
    assert (user_slot["booking_id"], user_slot["user_id"], user_slot["facility_id"], user_slot["slot_start_utc"]) == (
        booking_id, book["user_id"], "soccer", START_UTC,
    )
    projection = row(env, "facility_calendar_projections")
    job = row(env, "facility_calendar_sync_jobs")
    link = row(env, "facility_calendar_sync_links")
    event_id = "evt" + hashlib.sha256(f"zrent-facility:{SOCCER}:{START_UTC}".encode()).hexdigest()
    assert projection["event_id"] == job["event_id"] == event_id
    assert (projection["desired_version"], projection["applied_version"]) == (1, 0)
    assert (job["status"], job["projection_version"], job["attempts"]) == ("pending", 1, 0)
    assert job["next_retry_at"] == job["created_at"] == utc_text(NOW)
    assert link == {"request_id": req, "resource_id": SOCCER, "slot_start_utc": START_UTC,
                    "booking_id": booking_id, "booking_version": 1, "min_projection_version": 1}

    receipt = json.loads(by_request(env, "requests", req)["receipt_json"])
    assert set(receipt) == RECEIPT_KEYS and receipt["result"] == "verified"
    assert receipt["verifiedAt"] == record["data"]["verifiedAt"] == utc_text(NOW)
    assert (receipt["registryIndex"], receipt["registrySubindex"], receipt["credentialType"], receipt["network"]) == (
        REGISTRY, SUBINDEX, "Residence", "testnet",
    )
    op = row(env, "operations", where="action = 'facility_presentation'")
    assert op["status"] == "committed" and json.loads(op["result_json"]) == record
    with env.db.read() as conn:
        audit = {r["event_type"]: json.loads(r["metadata_json"]) for r in conn.execute(
            "SELECT * FROM audit_events WHERE request_id = ?", (req,),
        )}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert audit["booking.confirmed"] == {
        "action": "facility_booking", "version": 4, "ruleVersion": 1,
        "proofStatus": "verified", "businessStatus": "confirmed",
    }
    surfaces = json.dumps((receipt, record, projection, job, audit, op["result_json"]))
    for private in ("buildingId", "roomId", "B02", "holder", "walletAddress", "credentialEntry", "blockHash",
                    "issue-a", "occ-a", HOLDER_KEY, *presentation.values()):
        assert private not in surfaces
    assert req not in json.dumps((projection, job)) and book["user_id"] not in json.dumps((projection, job))
    assert set(record["data"]) == {"ruleVersion", "slot", "expiresAt", "verifiedAt", "bookingId", "bookingVersion"}
    assert count(env, "facility_capacity_allocations") == 0
    still_open = query(env, headers=OTHER).json()["items"]
    assert {datetime.fromisoformat(item["startAt"]).hour for item in still_open} == {9, 11, 12}


def assert_slot_conflict(env, response, req):
    result = check_result(response, "verified", "slot_conflict")
    assert (result["waitReason"], result["nextAction"], result["calendarSyncStatus"]) == (
        "waiting_user", "choose_another_slot", "not_applicable",
    )
    assert result["data"]["errorCode"] == "slot_conflict" and "bookingId" not in result["data"]
    assert by_request(env, "proof_requests", req)["consumed_at"] is not None
    receipt = json.loads(by_request(env, "requests", req)["receipt_json"])
    assert set(receipt) == RECEIPT_KEYS and receipt["verifiedAt"] == result["data"]["verifiedAt"]
    audit = row(env, "audit_events", where="request_id = ? AND event_type = 'request.proof_finalized'", args=(req,))
    assert audit["outcome"] == "verified" and json.loads(audit["metadata_json"])["errorCode"] == "slot_conflict"


def test_verified_conflict_releases_all_losing_rows(env):
    seed_other(env)
    a, pa = authorize(env)
    b, pb = authorize(env, user=OTHER, suffix="b")
    check_result(submit(env, a, pa), "verified", "confirmed")
    losing = submit(env, b, pb, user=OTHER)
    assert_slot_conflict(env, losing, b)
    assert submit(env, b, pb, user=OTHER).json() == losing.json()
    for table in set(TABLES) - {"facility_capacity_slots", "facility_capacity_allocations"}:
        assert count(env, table) == 1
    assert row(env, "facility_booking_user_slots")["user_id"] == RENTER["X-ZRent-User-Id"]


def test_concurrent_verified_requests_confirm_exactly_one_booking(env, monkeypatch):
    seed_other(env)
    a, pa = authorize(env)
    b, pb = authorize(env, user=OTHER, suffix="b")
    barrier = Barrier(2)
    verify = env.verifier.verify

    def together(presentation):
        barrier.wait(timeout=8)
        return verify(presentation)

    monkeypatch.setattr(env.verifier, "verify", together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(submit, env, a, pa)
        second = pool.submit(submit, env, b, pb, user=OTHER)
        results = [first.result(timeout=12), second.result(timeout=12)]
    assert sorted(r.json()["businessStatus"] for r in results) == ["confirmed", "slot_conflict"]
    assert all(r.status_code == 200 and r.json()["proofStatus"] == "verified" for r in results)
    assert count(env, "facility_bookings") == count(env, "facility_exclusive_allocations") == 1


def test_expired_challenge_and_draft_never_fetch_verifier_or_regenerate(env):
    short = make_draft(env, hour=9)
    long = make_draft(env, key="other")
    assert consent(env, short).status_code == 200
    proof = proof_request(env, short)
    presentation = wallet(env, proof)
    env.clock.now += timedelta(seconds=30)
    error(submit(env, short, presentation), 410, "request_expired")
    expired = by_request(env, "requests", short)
    assert (expired["version"], expired["proof_status"], expired["business_status"]) == (3, "expired", "expired")
    assert env.verifier.calls == 0
    error(env.client.get(path(short, "proof-request"), headers=RENTER), 410, "request_expired")
    error(consent(env, short, key="renew"), 410, "request_expired")
    assert by_request(env, "proof_requests", short)["challenge"] == proof["challenge"]
    assert count(env, "proof_requests") == 1
    env.clock.now = NOW + timedelta(minutes=30)
    error(consent(env, long, key="too-late"), 410, "request_expired")
    assert by_request(env, "requests", long)["business_status"] == "expired"
    assert read_request(env, long)["proofStatus"] == "expired"


def test_restart_recovers_committed_booking_and_original_operation_responses(env):
    slot = offer(env)
    original = draft(env, slot, "draft", RENTER).json()
    req = original["requestId"]
    confirm = consent(env, req).json()
    proof = proof_request(env, req)
    presentation = wallet(env, proof)
    committed = check_result(submit(env, req, presentation), "verified", "confirmed")
    env.clock.now += timedelta(hours=1)
    with TestClient(env.make_app()) as restarted:
        env.client = restarted
        assert read_request(env, req) == committed
        same = draft(env, slot, "draft", RENTER)
        assert same.status_code == 200 and same.json() == original
        assert consent(env, req).json() == confirm
        assert submit(env, req, presentation).json() == committed
        error(submit(env, req, presentation, key="new"), 409, "challenge_already_consumed")
        error(submit(env, req, outcome="user_cancelled"), 409, "idempotency_conflict")
        error(submit(env, req, presentation, user=OTHER), 404, "not_found_or_not_owned")
    assert env.verifier.calls == count(env, "facility_bookings") == 1


def test_wallet_outcomes_have_distinct_idempotent_state_transitions(env):
    req, proposed = authorize(env)
    cancelled = check_result(submit(env, req, outcome="user_cancelled", key="cancelled"),
                             "user_cancelled", "awaiting_proof", version=3)
    assert (cancelled["waitReason"], cancelled["nextAction"]) == ("waiting_user", "open_wallet")
    assert by_request(env, "proof_requests", req)["consumed_at"] is None
    assert submit(env, req, outcome="user_cancelled", key="cancelled").json() == cancelled
    check_result(submit(env, req, proposed, key="confirmed"), "verified", "confirmed", version=5)

    another = make_draft(env, key="later-slot", hour=11)
    assert consent(env, another, key="later-consent").status_code == 200
    response = submit(env, another, outcome="proof_not_obtained")
    denied = check_result(response, "proof_not_obtained", "failed", version=3)
    assert (denied["waitReason"], denied["nextAction"]) == ("waiting_user", "start_new_request")
    assert submit(env, another, outcome="proof_not_obtained").json() == denied
    assert by_request(env, "proof_requests", another)["consumed_at"] is not None
    assert by_request(env, "requests", another)["receipt_json"] is None
    assert count(env, "facility_bookings") == env.verifier.calls == 1


def test_verifier_unavailable_releases_attempt_and_retries_with_same_key(env):
    req, presentation = authorize(env)
    env.verifier.error = VerifierUnavailableError()
    response = submit(env, req, presentation)
    error(response, 503, "verifier_unavailable")
    assert response.json()["error"]["retryable"] is True
    pr = by_request(env, "proof_requests", req)
    assert all(pr[key] is None for key in (
        "attempt_id", "attempt_operation_id", "attempt_lease_until", "attempt_request_version", "consumed_at",
    ))
    op = row(env, "operations", where="action = 'facility_presentation'")
    assert (op["status"], op["result_json"]) == ("retryable", None)
    status = read_request(env, req)
    assert (status["proofStatus"], status["businessStatus"], status["version"]) == ("service_error", "awaiting_proof", 4)
    env.verifier.error = None
    check_result(submit(env, req, presentation), "verified", "confirmed", version=6)
    assert env.verifier.calls == 2 and count(env, "facility_bookings") == 1


def bump_rule(conn):
    conn.execute("""
        INSERT INTO facility_rule_versions
        SELECT facility_id, 2, opening_windows_json, allowed_durations_json, resource_rules_json, effective_at, created_at
        FROM facility_rule_versions WHERE facility_id = 'soccer' AND rule_version = 1
    """)
    conn.execute("UPDATE facilities SET current_rule_version = 2 WHERE facility_id = 'soccer'")


def test_capacity_release_survives_rule_change_v01(env):
    req, presentation = authorize(env)
    booking = submit(env, req, presentation).json()["data"]["bookingId"]
    resource = "test-capacity"
    slot = {"resource_id": resource, "slot_start_utc": START_UTC, "booking_id": booking}
    with env.db.write_transaction() as conn:
        conn.execute("""
            INSERT INTO facility_resources (resource_id,facility_id,kind,label,capacity,enabled)
            VALUES (?, 'soccer', 'capacity', 'Isolated capacity fixture', 1, 0)
        """, (resource,))
        claim_capacity_slot(conn, **slot, capacity=1, current_rule_version=1, frozen_rule_version=1)
        assert conn.execute("SELECT reserved FROM facility_capacity_slots").fetchone()[0] == 1
        assert conn.execute("SELECT quantity FROM facility_capacity_allocations").fetchone()[0] == 1
        with pytest.raises(CapacityConflict):
            claim_capacity_slot(conn, **slot, capacity=1, current_rule_version=1, frozen_rule_version=1)
        bump_rule(conn)
        conn.execute("UPDATE facility_capacity_slots SET capacity = 2, rule_version = 2")
        release_capacity_slot(conn, **slot)
        assert tuple(conn.execute("SELECT reserved, capacity, rule_version FROM facility_capacity_slots").fetchone()) == (0, 2, 2)
        assert conn.execute("SELECT count(*) FROM facility_capacity_allocations").fetchone()[0] == 0
        with pytest.raises(CapacityConflict):
            claim_capacity_slot(conn, **slot, capacity=2, current_rule_version=2, frozen_rule_version=1)
        with pytest.raises(CapacityConsistencyError):
            release_capacity_slot(conn, **slot)
        assert conn.execute("SELECT reserved FROM facility_capacity_slots").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["blackout", "resource_blackout", "rule_version", "disabled"])
def test_final_transaction_rechecks_live_availability(env, change):
    req, presentation = authorize(env)
    with env.db.write_transaction() as conn:
        if change == "rule_version":
            bump_rule(conn)
        elif change == "disabled":
            conn.execute("UPDATE facility_resources SET enabled = 0 WHERE resource_id = ?", (SOCCER,))
        else:
            conn.execute("""
                INSERT INTO facility_blackouts VALUES ('test-block', 'soccer', ?, ?, ?, 'active', 1, 1, ?, ?)
            """, (SOCCER if change == "resource_blackout" else None, START_UTC, END_UTC, utc_text(NOW), utc_text(NOW)))
    assert_slot_conflict(env, submit(env, req, presentation), req)
    assert all(count(env, table) == 0 for table in TABLES)


def test_same_renter_cannot_take_a_second_booking_for_the_same_hour(env):
    req, presentation = authorize(env)
    second, second_presentation = authorize(env, suffix="second")
    check_result(submit(env, req, presentation), "verified", "confirmed")
    assert_slot_conflict(env, submit(env, second, second_presentation, key="second"), second)
    assert count(env, "facility_booking_user_slots") == count(env, "facility_exclusive_allocations") == 1


def test_mismatched_presentation_context_and_target_digest_fail_before_verifier(env):
    req, proposed = authorize(env)
    error(submit(env, req, {**proposed, "presentationContext": "other-challenge"}), 422, "invalid_input")
    assert env.verifier.calls == 0 and by_request(env, "proof_requests", req)["attempt_id"] is None
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE consents SET target_digest = 'mismatch' WHERE request_id = ?", (req,))
    error(submit(env, req, proposed), 409, "stale_version")
    assert env.verifier.calls == 0 and by_request(env, "proof_requests", req)["consumed_at"] is None
    assert count(env, "facility_bookings") == 0


@pytest.mark.parametrize("source", ["other_holder", "parking_statement", "review_challenge"])
def test_proof_is_bound_to_this_resident_request_and_purpose(env, source):
    seed_other(env)
    req, _ = authorize(env)
    proof = proof_request(env, req)
    if source == "other_holder":
        presentation = wallet(env, proof, user=OTHER)
    else:
        if source == "parking_statement":
            url, body = "/api/requests", {"action": "parking_general", "target": {"zoneId": "B"}}
        else:
            url, body = "/api/review-drafts", DRAFT
        created = env.client.post(url, headers={**RENTER, "Idempotency-Key": "other-purpose"}, json=body)
        assert created.status_code == 201, created.text
        other = created.json()["requestId"]
        body = {"expectedVersion": 1}
        if source == "review_challenge":
            body["confirmedContentVersion"] = 1
        assert consent(env, other, key="other-purpose", body=body).status_code == 200
        other_proof = proof_request(env, other)
        other_presentation = wallet(env, other_proof)
        check_result(submit(env, other, other_presentation, key=None), "verified",
                     "completed" if source == "parking_statement" else "published", version=3)
        if source == "parking_statement":
            assert other_proof["statement"]["set"] == ZONES["B"]
            # The recorded verifier response has the parking statement under this request's challenge.
            presentation = wallet(env, {**other_proof, "challenge": proof["challenge"]})
        else:
            assert other_proof["statement"] == proof["statement"]
            presentation = {**other_presentation, "presentationContext": proof["challenge"]}
    response = submit(env, req, presentation)
    rejected = check_result(response, "verification_failed", "failed")
    assert "bookingId" not in rejected["data"] and "verifiedAt" not in rejected["data"]
    assert by_request(env, "requests", req)["receipt_json"] is None
    assert by_request(env, "proof_requests", req)["consumed_at"] is not None
    assert count(env, "facility_bookings") == 0


def test_same_operation_in_progress_returns_202_and_conflicting_keys_return_409(env):
    req, presentation = authorize(env)
    env.verifier.block = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(submit, env, req, presentation)
        try:
            assert env.verifier.entered.wait(5)
            verifying = check_result(submit(env, req, presentation), "verifying", "processing", code=202, version=3)
            assert (verifying["waitReason"], verifying["nextAction"]) == ("waiting_service", "refresh_request")
            pr = by_request(env, "proof_requests", req)
            assert (pr["attempt_request_version"], pr["attempt_operation_id"]) == (3, "submit")
            assert datetime.fromisoformat(pr["attempt_lease_until"]) == NOW + timedelta(seconds=30)
            error(submit(env, req, presentation, key="different"), 409, "verification_in_progress")
            error(submit(env, req, presentation, key=None), 409, "verification_in_progress")
            error(submit(env, req, {**presentation, "presentationContext": "different"}), 409, "idempotency_conflict")
        finally:
            env.verifier.release.set()
        check_result(in_flight.result(timeout=10), "verified", "confirmed")
    assert env.verifier.calls == 1


@pytest.mark.parametrize("recover_by_read", [False, True])
def test_expired_attempt_cannot_overwrite_new_attempt(env, monkeypatch, recover_by_read):
    req, first = authorize(env)
    second = wallet(env, proof_request(env, req))
    entered, release = Event(), Event()
    verify = env.verifier.verify

    def hold_first(presentation):
        if presentation == first:
            entered.set()
            assert release.wait(8)
        return verify(presentation)

    monkeypatch.setattr(env.verifier, "verify", hold_first)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(submit, env, req, first)
        try:
            assert entered.wait(5)
            env.clock.now += timedelta(seconds=31)
            if recover_by_read:
                state = read_request(env, req)
                assert (state["version"], state["proofStatus"], state["businessStatus"]) == (
                    4, "service_error", "awaiting_proof",
                )
                assert by_request(env, "proof_requests", req)["attempt_id"] is None
            result = submit(env, req, second, key="takeover")
            check_result(result, "verified", "confirmed", version=6 if recover_by_read else 5)
        finally:
            release.set()
        error(old.result(timeout=10), 409, "stale_version")
    assert row(env, "operations", where="operation_id = 'submit'")["status"] == "retryable"
    assert read_request(env, req) == result.json() and count(env, "facility_bookings") == 1


def test_residence_is_rechecked_before_wallet_and_at_final_commit(env, monkeypatch):
    req, proposed = authorize(env)

    def revoke(stamp):
        with env.db.write_transaction() as conn:
            conn.execute("UPDATE occupancies SET revoked_at = ? WHERE occupancy_id = 'occ-a'", (stamp,))

    revoke(utc_text(NOW))
    error(env.client.get(path(req, "proof-request"), headers=RENTER), 422, "residence_required")
    error(submit(env, req, proposed), 422, "residence_required")
    assert env.verifier.calls == 0
    revoke(None)
    verify = env.verifier.verify

    def verify_and_revoke(presentation):
        result = verify(presentation)
        revoke(utc_text(NOW))
        return result

    monkeypatch.setattr(env.verifier, "verify", verify_and_revoke)
    check_result(submit(env, req, proposed), "verification_failed", "failed")
    assert count(env, "facility_bookings") == 0 and by_request(env, "requests", req)["receipt_json"] is None


def test_agent_badge_is_rechecked_at_consent_and_proof_submission(env):
    slot = offer(env)
    info = run(env, user=RENTER)
    created = tool(env, info, "create_facility_booking_request", {"slotOfferId": slot})
    assert created.status_code == 200, created.text
    req = created.json()["requestId"]
    env.svc.badge_gate.mode = "revoked"
    error(consent(env, req), 403, "agent_untrusted")
    assert count(env, "consents") == 0
    env.svc.badge_gate.mode = "active"
    assert consent(env, req).status_code == 200
    proof = proof_request(env, req)
    env.svc.badge_gate.mode = "card_hash_mismatch"
    error(env.client.get(path(req, "proof-request"), headers=RENTER), 403, "agent_untrusted")
    error(submit(env, req, wallet(env, proof)), 403, "agent_untrusted")
    assert env.verifier.calls == 0 and by_request(env, "proof_requests", req)["attempt_id"] is None


def test_unmapped_soccer_fails_closed_without_calendar_calls_or_booking(env):
    env.svc.facility_queries.calendar_map.pop(SOCCER)
    error(query(env), 503, "availability_unknown")
    assert not env.fake.calls
    assert row(env, "facility_resources")["calendar_id"] == SOCCER_CALENDAR_ID
    assert count(env, "facility_slot_offers") == 0 and all(count(env, table) == 0 for table in TABLES)


def test_unexpected_outbox_error_rolls_back_booking_allocations_and_receipt(env):
    req, proposed = authorize(env)
    with env.db.write_transaction() as conn:
        conn.execute("""
            CREATE TRIGGER fail_projection BEFORE INSERT ON facility_calendar_sync_jobs
            BEGIN SELECT RAISE(ABORT, 'test outbox storage failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="test outbox storage failure"):
        submit(env, req, proposed)
    assert all(count(env, table) == 0 for table in TABLES)
    assert by_request(env, "proof_requests", req)["consumed_at"] is None
    assert by_request(env, "requests", req)["receipt_json"] is None
    assert row(env, "operations", where="action = 'facility_presentation'")["status"] == "in_progress"


def test_projection_reuses_existing_event_and_advances_only_desired_version(env):
    req, proposed = authorize(env)
    with env.db.write_transaction() as conn:
        ensure_facility_slot(conn, SOCCER, START_UTC)
        conn.execute("""
            INSERT INTO facility_calendar_projections (
                resource_id, slot_start_utc, event_id, desired_version, applied_version, updated_at
            ) VALUES (?, ?, 'prior-event', 2, 2, ?)
        """, (SOCCER, START_UTC, utc_text(NOW)))
    result = check_result(submit(env, req, proposed), "verified", "confirmed")
    assert result["calendarSyncStatus"] == "pending"
    projection = row(env, "facility_calendar_projections")
    assert (projection["event_id"], projection["desired_version"], projection["applied_version"]) == ("prior-event", 3, 2)
    job = row(env, "facility_calendar_sync_jobs")
    assert (job["event_id"], job["status"], job["projection_version"]) == ("prior-event", "pending", 3)
    assert by_request(env, "facility_calendar_sync_links", req)["min_projection_version"] == 3


def test_short_remaining_window_bounds_the_http_verifier_and_attempt(env, monkeypatch):
    req = make_draft(env, hour=9)
    assert consent(env, req).status_code == 200
    proposed = wallet(env, proof_request(env, req))
    env.clock.now += timedelta(seconds=24)

    class BudgetVerifier:
        def __init__(self, endpoint, timeout_seconds=20):
            self.endpoint = endpoint
            self.timeout_seconds = timeout_seconds

        def verify(self, presentation):
            assert self.timeout_seconds == 6
            attempt = by_request(env, "proof_requests", req)
            assert attempt["attempt_lease_until"] == attempt["expires_at"]
            return env.verifier.verify(presentation)

    monkeypatch.setattr(business_service, "HttpConcordiumVerifier", BudgetVerifier)
    monkeypatch.setattr(env.svc, "verifier", BudgetVerifier(URL))
    check_result(submit(env, req, proposed), "verified", "confirmed")
