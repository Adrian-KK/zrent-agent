import hashlib
import json
import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import get_args

import pytest
from pydantic import SecretStr

from app.business import service as business_service
from app.business.service import CallerContext, PropertyCaller, _facility_slot_delta
from app.business.facility_time import utc_text
from app.db.facilities import SOCCER_CALENDAR_ID
from app.runtime.facility_tools import DRAFT_TOOLS, FacilityToolName
from test_facilities_d2 import NOW, QUERY, SOCCER, draft, error, query, run, tool
from test_facilities_d3 import (
    OTHER, RECEIPT_KEYS, RENTER, by_request, check_result, consent, count, env, offer, path,
    proof_request, read_request, row, seed_other, submit, wallet,
)


CANCEL = "facility_cancel"
RESCHEDULE = "facility_reschedule"
BOOKING_TABLES = (
    "facility_bookings", "facility_booking_residence_links", "facility_booking_user_slots",
    "facility_exclusive_allocations", "facility_capacity_allocations", "facility_capacity_slots",
    "facility_calendar_projections", "facility_calendar_sync_jobs", "facility_calendar_sync_links",
)
SAFE_AUDIT = {"action", "version", "ruleVersion", "proofStatus", "businessStatus", "errorCode"}


def all_rows(env, table, where="1", args=()):
    with env.db.read() as conn:
        return [dict(record) for record in conn.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY rowid", args)]


def state(env):
    return {table: all_rows(env, table) for table in BOOKING_TABLES}


def booking(env, booking_id):
    return row(env, "facility_bookings", where="booking_id = ?", args=(booking_id,))


def details(env, booking_id, user=RENTER):
    return env.client.get(f"/api/bookings/{booking_id}", headers=user)


def make_booking(env, key, *, hour=10, user=RENTER, offered=None, result="confirmed"):
    response = draft(env, offered or offer(env, user, hour), key + "-draft", user)
    assert response.status_code == 201, response.text
    req = response.json()["requestId"]
    check_result(consent(env, req, key=key + "-consent", user=user), "awaiting_proof", "awaiting_proof", version=2)
    proof = proof_request(env, req, user)
    return check_result(submit(env, req, wallet(env, proof, user=user), key=key + "-proof", user=user),
                        "verified", result)


def change(env, action, old, key, *, new_offer=None, version=1, user=RENTER, extra=None):
    target = {"bookingId": old, "expectedVersion": version, **(extra or {})}
    if new_offer is not None:
        target["slotOfferId"] = new_offer
    return env.client.post("/api/requests", headers={**user, "Idempotency-Key": key},
                           json={"action": action, "target": target})


def make_change(env, action, old, key, *, new_offer=None, version=1, user=RENTER):
    response = change(env, action, old, key, new_offer=new_offer, version=version, user=user)
    proof_status = "not_required" if action == CANCEL else "not_started"
    return check_result(response, proof_status, "awaiting_confirmation", code=201, version=1)


def prepare_reschedule(env, old, key, new_offer, user=RENTER):
    req = make_change(env, RESCHEDULE, old, key + "-draft", new_offer=new_offer, user=user)["requestId"]
    check_result(consent(env, req, key=key + "-consent", user=user), "awaiting_proof", "awaiting_proof", version=2)
    proof = proof_request(env, req, user)
    return req, wallet(env, proof, user=user)


def assert_verified_failure(env, response, status, request_id):
    result = check_result(response, "verified", status)
    assert (result["waitReason"], result["nextAction"], result["calendarSyncStatus"]) == (
        "waiting_user", "refresh_request" if status == "stale_version" else "choose_another_slot", "not_applicable",
    )
    assert result["data"]["errorCode"] == status
    assert "bookingId" not in result["data"]
    assert by_request(env, "proof_requests", request_id)["consumed_at"]
    receipt = json.loads(by_request(env, "requests", request_id)["receipt_json"])
    assert set(receipt) == RECEIPT_KEYS
    assert (receipt["result"], receipt["verifiedAt"]) == ("verified", result["data"]["verifiedAt"])


def assert_audit(env, event, request_id):
    record = row(env, "audit_events", where="event_type = ? AND request_id = ?", args=(event, request_id))
    metadata = json.loads(record["metadata_json"])
    assert metadata and metadata.keys() <= SAFE_AUDIT
    assert all(type(value) in (str, int) for value in metadata.values())
    return metadata


def assert_projection(env, start, desired, links):
    view = row(env, "facility_calendar_projections", where="slot_start_utc = ?", args=(start,))
    assert view["desired_version"] == desired
    assert view["event_id"] == "evt" + hashlib.sha256(f"zrent-facility:{SOCCER}:{start}".encode()).hexdigest()
    jobs = all_rows(env, "facility_calendar_sync_jobs", "slot_start_utc = ?", (start,))
    assert [job["projection_version"] for job in jobs] == list(range(1, desired + 1))
    assert all(job["status"] == "pending" and job["event_id"] == view["event_id"] for job in jobs)
    assert all("user_id" not in entry and "request_id" not in entry and "booking_id" not in entry
               for entry in [view, *jobs])
    records = all_rows(env, "facility_calendar_sync_links",
                       "slot_start_utc = ? AND min_projection_version = ?", (start, desired))
    assert {(link["request_id"], link["booking_id"], link["booking_version"]) for link in records} == links


def enable_test_overlap(env, *, capacity=False):
    with env.db.write_transaction() as conn:
        conn.execute("""
            INSERT INTO facility_rule_versions (
                facility_id, rule_version, opening_windows_json, allowed_durations_json,
                resource_rules_json, effective_at, created_at
            ) SELECT facility_id, 2, opening_windows_json, '[60, 120]', resource_rules_json, ?, ?
              FROM facility_rule_versions WHERE facility_id = 'soccer' AND rule_version = 1
        """, (utc_text(NOW), utc_text(NOW)))
        conn.execute("UPDATE facilities SET current_rule_version = 2 WHERE facility_id = 'soccer'")
        if capacity:
            conn.execute("UPDATE facility_resources SET kind = 'capacity', capacity = 3 WHERE resource_id = ?", (SOCCER,))


def two_hour_offers(env, user=RENTER):
    result = query(env, {**QUERY, "durationMinutes": 120}, headers=user)
    assert result.status_code == 200, result.text
    return {datetime.fromisoformat(item["startAt"]).hour: item["slotOfferId"] for item in result.json()["items"]}


def test_cancel_draft_is_private_immutable_and_holds_no_new_inventory(env):
    seed_other(env)
    contender = offer(env, OTHER)
    original = make_booking(env, "old")["data"]
    bk = original["bookingId"]
    before = state(env)
    challenge_count = count(env, "proof_requests")

    made = make_change(env, CANCEL, bk, "cancel-draft")
    assert (made["waitReason"], made["nextAction"], made["calendarSyncStatus"]) == (
        "waiting_user", "open_confirm_card", "not_applicable",
    )
    assert made["data"] == {"ruleVersion": 1, "expiresAt": "2026-12-04T09:29:30.000-05:00", "oldBooking": {
        "bookingId": bk, "bookingVersion": 1, "slot": original["slot"],
    }}
    with pytest.raises(sqlite3.IntegrityError, match="snapshots are immutable"):
        with env.db.write_transaction() as conn:
            conn.execute("UPDATE requests SET target_json = '{}' WHERE request_id = ?", (made["requestId"],))
    duplicate = change(env, CANCEL, bk, "cancel-draft")
    assert duplicate.status_code == 200 and duplicate.json() == made
    error(change(env, CANCEL, bk, "cancel-draft", version=2), 409, "idempotency_conflict")
    error(change(env, CANCEL, bk, "other", user=OTHER), 404, "not_found_or_not_owned")
    error(change(env, CANCEL, "missing", "missing"), 404, "not_found_or_not_owned")
    for bad_version in (0, True, "1"):
        error(change(env, CANCEL, bk, "invalid", version=bad_version), 422, "invalid_input")
    error(change(env, CANCEL, bk, "invalid", extra={"userId": "spoof"}), 422, "invalid_input")
    assert count(env, "proof_requests") == challenge_count and state(env) == before
    make_booking(env, "contender", user=OTHER, offered=contender, result="slot_conflict")
    assert state(env) == before


def test_cancel_consent_releases_all_occupation_and_replays_without_wallet(env):
    original = make_booking(env, "old")
    bk = original["data"]["bookingId"]
    old = booking(env, bk)
    made = make_change(env, CANCEL, bk, "cancel")["requestId"]
    verifier_calls = env.verifier.calls
    proof_count = count(env, "proof_requests")
    stayed = all_rows(env, "facility_booking_residence_links")
    res = check_result(consent(env, made), "not_required", "completed", version=2)
    assert (res["waitReason"], res["nextAction"], res["calendarSyncStatus"]) == ("none", "none", "pending")
    assert (res["data"]["bookingId"], res["data"]["bookingVersion"]) == (bk, 2)
    assert res["data"]["oldBooking"]["slot"] == original["data"]["slot"]
    assert booking(env, bk) == {**old, "status": "cancelled", "version": 2, "updated_at": utc_text(NOW)}
    assert not all_rows(env, "facility_exclusive_allocations")
    assert not all_rows(env, "facility_booking_user_slots")
    assert all_rows(env, "facility_booking_residence_links") == stayed
    assert_projection(env, old["start_utc"], 2, {(made, bk, 2)})
    assert by_request(env, "consents", made)["purpose"] == CANCEL
    op = row(env, "operations", where="resource_id = ? AND action = 'consent'", args=(made,))
    assert op["status"] == "committed" and json.loads(op["result_json"]) == res
    assert assert_audit(env, "booking.cancelled", made)["proofStatus"] == "not_required"
    assert not all_rows(env, "facility_entry_challenges")
    assert count(env, "proof_requests") == proof_count and env.verifier.calls == verifier_calls
    assert consent(env, made).json() == res
    error(consent(env, made, key="different"), 409, "stale_version")
    seed_other(env)
    replacement = make_booking(env, "other", user=OTHER)
    assert replacement["data"]["slot"] == original["data"]["slot"]
    assert replacement["data"]["bookingId"] != bk


@pytest.mark.parametrize("invalidated", ["version", "cancelled", "superseded", "completed", "started"])
def test_cancel_stale_consent_persists_without_reviving_old_booking(env, invalidated):
    booking_hour = 9 if invalidated == "started" else 10
    bk = make_booking(env, "old", hour=booking_hour)["data"]["bookingId"]
    req = make_change(env, CANCEL, bk, "cancel", version=2 if invalidated == "version" else 1)["requestId"]
    if invalidated == "cancelled":
        first = make_change(env, CANCEL, bk, "first")["requestId"]
        check_result(consent(env, first, key="first"), "not_required", "completed", version=2)
        late = make_change(env, CANCEL, bk, "already-cancelled")["requestId"]
        error(consent(env, late, key="already-cancelled"), 409, "stale_version")
    elif invalidated == "superseded":
        move, proof = prepare_reschedule(env, bk, "move", offer(env, hour=11))
        check_result(submit(env, move, proof), "verified", "confirmed")
    elif invalidated in {"completed", "started"}:
        old = booking(env, bk)
        env.clock.now = datetime.fromisoformat(old["end_utc" if invalidated == "completed" else "start_utc"])
        if invalidated == "completed":
            assert env.svc.sweep_completed_facility_bookings() == [bk]
    before = state(env)
    errors = [consent(env, req), consent(env, req)]
    for response in errors:
        error(response, 409, "stale_version")
        assert response.json()["error"]["nextAction"] == "refresh_request"
    original = read_request(env, req)
    assert (original["proofStatus"], original["businessStatus"], original["version"], original["data"]["errorCode"]) == (
        "not_required", "stale_version", 2, "stale_version",
    )
    assert not all_rows(env, "consents", "request_id = ?", (req,))
    assert not all_rows(env, "proof_requests", "request_id = ?", (req,))
    assert json.loads(row(env, 'operations', where="resource_id = ? AND action = 'consent'", args=(req,))["result_json"])["requestId"] == req
    assert state(env) == before
    detail = details(env, bk).json()
    if invalidated != "version":
        assert detail["allowedActions"] == []


def test_cancel_can_finish_after_retirement_and_global_disable(env):
    bk = make_booking(env, "old")["data"]["bookingId"]
    req = make_change(env, CANCEL, bk, "cancel")["requestId"]
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE occupancies SET revoked_at = ?", (utc_text(NOW),))
    env.settings.zrent_residence_registry_index = None
    env.settings.zrent_enable_facilities = False
    error(change(env, CANCEL, bk, "disabled"), 422, "unsupported_action")
    for phase in range(2):
        error(env.client.get(path(req, "proof-request"), headers=RENTER), 422, "proof_not_required")
        error(submit(env, req, outcome="user_cancelled"), 422, "proof_not_required")
        if phase == 0:
            check_result(consent(env, req), "not_required", "completed", version=2)
    assert booking(env, bk)["status"] == "cancelled" and env.verifier.calls == 1
    assert not all_rows(env, "proof_requests", "request_id = ?", (req,))


def test_cancel_expiry_and_request_version_are_distinct_from_booking_stale(env):
    bk = make_booking(env, "old")["data"]["bookingId"]
    req = make_change(env, CANCEL, bk, "cancel")["requestId"]
    error(consent(env, req, key="wrong-version", body={"expectedVersion": 2}), 409, "stale_version")
    error(consent(env, req, key="content", body={"expectedVersion": 1, "confirmedContentVersion": 1}),
          422, "invalid_input")
    assert read_request(env, req)["version"] == 1
    env.clock.now += timedelta(minutes=30)
    error(consent(env, req), 410, "request_expired")
    expired = read_request(env, req)
    assert (expired["proofStatus"], expired["businessStatus"], expired["version"]) == ("not_required", "expired", 2)
    assert booking(env, bk)["status"] == "confirmed"


def test_reschedule_draft_validates_both_references_and_freezes_both_slots(env, monkeypatch):
    same = offer(env)
    old = make_booking(env, "old", offered=same)["data"]
    bk = old["bookingId"]
    next_slot = offer(env, hour=11)
    other_slot = offer(env, OTHER, 12)
    before = state(env)
    made = make_change(env, RESCHEDULE, bk, "reschedule", new_offer=next_slot)
    assert made["data"]["oldBooking"] == {"bookingId": bk, "bookingVersion": 1, "slot": old["slot"]}
    assert made["data"]["slot"]["startAt"] == "2026-12-04T11:00:00.000-05:00"
    assert made["data"]["slot"]["ruleVersion"] == made["data"]["ruleVersion"] == 1
    with pytest.raises(sqlite3.IntegrityError, match="snapshots are immutable"):
        with env.db.write_transaction() as conn:
            conn.execute("UPDATE requests SET policy_snapshot_json = '{}' WHERE request_id = ?", (made["requestId"],))
    duplicate = change(env, RESCHEDULE, bk, "reschedule", new_offer=next_slot)
    assert duplicate.status_code == 200 and duplicate.json() == made
    error(change(env, RESCHEDULE, bk, "reschedule", new_offer=next_slot, version=2), 409, "idempotency_conflict")
    error(change(env, RESCHEDULE, bk, "same", new_offer=same), 422, "invalid_input")
    error(change(env, RESCHEDULE, bk, "other-offer", new_offer=other_slot), 404, "not_found_or_not_owned")
    error(change(env, RESCHEDULE, bk, "other-booking", new_offer=other_slot, user=OTHER), 404,
          "not_found_or_not_owned")
    error(change(env, RESCHEDULE, "missing", "missing", new_offer=next_slot), 404, "not_found_or_not_owned")
    freezer = env.svc._freeze_facility_offer
    with monkeypatch.context() as patch:
        patch.setattr(env.svc, "_freeze_facility_offer",
                      lambda *a: {**freezer(*a), "facilityId": "gym"})
        error(change(env, RESCHEDULE, bk, "wrong-facility", new_offer=next_slot), 422, "invalid_input")
    env.clock.now += timedelta(seconds=120)
    error(change(env, RESCHEDULE, bk, "expired-offer", new_offer=next_slot), 410, "slot_offer_expired")
    assert state(env) == before


def test_reschedule_consent_checks_stale_before_creating_proof(env):
    bk = make_booking(env, "old")["data"]["bookingId"]
    req = make_change(env, RESCHEDULE, bk, "change", new_offer=offer(env, hour=11), version=2)["requestId"]
    before = state(env)
    for _ in range(2):
        error(consent(env, req), 409, "stale_version")
    result = read_request(env, req)
    assert (result["proofStatus"], result["businessStatus"], result["nextAction"], result["version"]) == (
        "not_started", "stale_version", "refresh_request", 2,
    )
    assert not all_rows(env, "proof_requests", "request_id = ?", (req,))
    assert not all_rows(env, "consents", "request_id = ?", (req,))
    assert state(env) == before


@pytest.mark.parametrize("hour,seconds", [(9, 30), (10, 600)])
def test_reschedule_binds_new_intent_and_old_start_deadline(env, hour, seconds):
    seed_other(env)
    contender = offer(env, OTHER, hour)
    original = make_booking(env, "old", hour=hour)
    bk = original["data"]["bookingId"]
    req = make_change(env, RESCHEDULE, bk, "change", new_offer=offer(env, hour=11))["requestId"]
    before = state(env)
    auth = check_result(consent(env, req), "awaiting_proof", "awaiting_proof", version=2)
    assert (auth["waitReason"], auth["nextAction"]) == ("waiting_wallet", "open_wallet")
    assert consent(env, req).json() == auth
    proof = proof_request(env, req)
    assert proof_request(env, req) == proof
    record = by_request(env, "consents", req)
    pr = by_request(env, "proof_requests", req)
    request = by_request(env, "requests", req)
    target = json.loads(request["target_json"])
    assert target["bookingId"] == bk and target["expectedVersion"] == 1
    context = {"action": RESCHEDULE, "target": target}

    def digest(data):
        return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    assert record["target_digest"] == digest(context)
    assert json.loads(request["policy_snapshot_json"])["scope"] == RESCHEDULE
    assert len(proof["statement"]["set"]) == 18
    assert pr["binding_digest"] == digest({
        **context, "userId": RENTER["X-ZRent-User-Id"], "requestId": req, "consentId": record["consent_id"],
        "confirmedVersion": 1, "ruleVersion": 1, "expectedCredentialPolicy": {
            key: proof[key] for key in ("registryIndex", "registrySubindex", "credentialType", "network", "statement")
        }, "challenge": proof["challenge"],
    })
    assert datetime.fromisoformat(pr["expires_at"]) == datetime.fromisoformat(record["expires_at"]) == (
        NOW + timedelta(seconds=seconds)
    )
    assert state(env) == before
    calls = env.verifier.calls
    original_challenge = by_request(env, "proof_requests", original["requestId"])["challenge"]
    error(submit(env, req, {"presentationContext": original_challenge}), 422, "invalid_input")
    assert env.verifier.calls == calls and pr == by_request(env, "proof_requests", req)
    make_booking(env, "contender", user=OTHER, offered=contender, result="slot_conflict")
    assert state(env) == before


def test_reschedule_success_releases_and_transfers_business_and_projection_links(env):
    original = make_booking(env, "old", hour=9)
    old_id = original["data"]["bookingId"]
    old = booking(env, old_id)
    old_residence = row(env, "facility_booking_residence_links", where="booking_id = ?", args=(old_id,))
    req, presentation = prepare_reschedule(env, old_id, "move", offer(env, hour=11))
    res = check_result(submit(env, req, presentation, key="move-proof"), "verified", "confirmed")
    assert submit(env, req, presentation, key="move-proof").json() == res
    data = res["data"]
    new_id = data["bookingId"]
    new = booking(env, new_id)
    assert (new["version"], new["supersedes_booking_id"], new["request_id"]) == (1, old_id, req)
    assert res["calendarSyncStatus"] == "pending" and data["bookingVersion"] == 1
    assert data["oldBooking"] == {"bookingId": old_id, "bookingVersion": 2, "slot": original["data"]["slot"]}
    assert booking(env, old_id) == {**old, "status": "superseded", "version": 2, "updated_at": utc_text(NOW)}
    for table in ("facility_exclusive_allocations", "facility_booking_user_slots"):
        assert {(r["booking_id"], r["slot_start_utc"]) for r in all_rows(env, table)} == {
            (new_id, new["start_utc"]),
        }
    assert all_rows(env, "facility_booking_residence_links") == [old_residence, {**old_residence, "booking_id": new_id}]
    receipt = json.loads(by_request(env, "requests", req)["receipt_json"])
    assert set(receipt) == RECEIPT_KEYS and receipt["verifiedAt"] == data["verifiedAt"]
    assert assert_audit(env, "booking.rescheduled", req)["businessStatus"] == "confirmed"
    assert_projection(env, old["start_utc"], 2, {(req, old_id, 2)})
    assert_projection(env, new["start_utc"], 1, {(req, new_id, 1)})
    assert details(env, old_id).json()["replacementBookingId"] == new_id
    seed_other(env)
    rebooked = make_booking(env, "rebooked", hour=9, user=OTHER)
    assert rebooked["data"]["slot"] == original["data"]["slot"]
    slots = query(env, headers=OTHER).json()["items"]
    assert data["slot"]["startAt"] not in [slot["startAt"] for slot in slots]


@pytest.mark.parametrize("old,new,expected", [
    ({9, 10}, {10, 11}, ([10], [11], [9])),
    ({9, 10}, {9, 10}, ([9, 10], [], [])),
    ({9, 10}, {11, 12}, ([], [11, 12], [9, 10])),
    (set(), {10}, ([], [10], [])),
    ({10}, set(), ([], [], [10])),
    (set(), set(), ([], [], [])),
])
def test_deltas_are_sorted_and_disjoint(old, new, expected):
    assert _facility_slot_delta({(SOCCER, hour) for hour in old}, {(SOCCER, hour) for hour in new}) == tuple(
        [(SOCCER, hour) for hour in group] for group in expected
    )


@pytest.mark.parametrize("capacity", [False, True])
def test_reschedule_overlap_transfers_ownership_and_projects_each_key_once(env, monkeypatch, capacity):
    enable_test_overlap(env, capacity=capacity)
    offers = two_hour_offers(env)
    old_id = make_booking(env, "old", offered=offers[10])["data"]["bookingId"]
    old = booking(env, old_id)
    claims, releases = [], []
    claim, release = business_service.claim_capacity_slot, business_service.release_capacity_slot

    def record_claim(conn, **kwargs):
        claims.append(kwargs)
        return claim(conn, **kwargs)

    def record_release(conn, **kwargs):
        releases.append(kwargs)
        return release(conn, **kwargs)

    monkeypatch.setattr(business_service, "claim_capacity_slot", record_claim)
    monkeypatch.setattr(business_service, "release_capacity_slot", record_release)
    req, presentation = prepare_reschedule(env, old_id, "move", offers[11])
    res = check_result(submit(env, req, presentation), "verified", "confirmed")
    new_id = res["data"]["bookingId"]
    intersect = booking(env, new_id)["start_utc"]
    added = old["end_utc"]
    assert_projection(env, old["start_utc"], 2, {(req, old_id, 2)})
    assert_projection(env, intersect, 2, {(req, old_id, 2), (req, new_id, 1)})
    assert_projection(env, added, 1, {(req, new_id, 1)})
    for table in ("facility_booking_user_slots", "facility_capacity_allocations" if capacity
                  else "facility_exclusive_allocations"):
        assert {(r["booking_id"], r["slot_start_utc"]) for r in all_rows(env, table)} == {
            (new_id, intersect), (new_id, added),
        }
    if capacity:
        assert [(c["booking_id"], c["slot_start_utc"]) for c in claims] == [(new_id, added)]
        assert [(r["booking_id"], r["slot_start_utc"]) for r in releases] == [(old_id, old["start_utc"])]
        assert {r["slot_start_utc"]: r["reserved"] for r in all_rows(env, "facility_capacity_slots")} == {
            old["start_utc"]: 0, intersect: 1, added: 1,
        }
        cancel = make_change(env, CANCEL, new_id, "cancel")["requestId"]
        check_result(consent(env, cancel, key="cancel"), "not_required", "completed", version=2)
        assert not all_rows(env, "facility_capacity_allocations")
        assert all(slot["reserved"] == 0 for slot in all_rows(env, "facility_capacity_slots"))


def test_reschedule_cannot_ignore_a_different_booking_for_same_user(env):
    a_offer, b_offer, free = (offer(env, hour=hour) for hour in (9, 10, 11))
    a = make_booking(env, "a", offered=a_offer)["data"]["bookingId"]
    b = make_booking(env, "b", offered=b_offer)["data"]["bookingId"]
    before = state(env)
    req, presentation = prepare_reschedule(env, a, "conflict", b_offer)
    assert_verified_failure(env, submit(env, req, presentation, key="conflict"), "slot_conflict", req)
    assert state(env) == before
    req, presentation = prepare_reschedule(env, a, "move", free)
    new = check_result(submit(env, req, presentation, key="move"), "verified", "confirmed")["data"]["bookingId"]
    assert booking(env, b) == next(r for r in before["facility_bookings"] if r["booking_id"] == b)
    for table in ("facility_exclusive_allocations", "facility_booking_user_slots"):
        assert {record["booking_id"] for record in all_rows(env, table)} == {b, new}
        assert count(env, table) == 2


def test_r09_new_slot_taken_during_wallet_wait_preserves_old_booking(env):
    seed_other(env)
    contender = offer(env, OTHER, 11)
    bk = make_booking(env, "old")["data"]["bookingId"]
    req, presentation = prepare_reschedule(env, bk, "change", offer(env, hour=11))
    make_booking(env, "contender", offered=contender, user=OTHER)
    before = state(env)
    assert_verified_failure(env, submit(env, req, presentation, key="move"), "slot_conflict", req)
    assert state(env) == before
    assert details(env, bk).json()["status"] == "confirmed"
    assert assert_audit(env, "request.proof_finalized", req)["errorCode"] == "slot_conflict"


def test_r09_cancel_commits_while_reschedule_verifier_waits(env):
    bk = make_booking(env, "old")["data"]["bookingId"]
    req, presentation = prepare_reschedule(env, bk, "change", offer(env, hour=11))
    env.verifier.block = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(submit, env, req, presentation)
        try:
            assert env.verifier.entered.wait(5)
            cancel = make_change(env, CANCEL, bk, "cancel")["requestId"]
            check_result(consent(env, cancel, key="cancel"), "not_required", "completed", version=2)
            before = state(env)
        finally:
            env.verifier.release.set()
        assert_verified_failure(env, result.result(timeout=5), "stale_version", req)
    assert state(env) == before
    assert booking(env, bk)["status"] == "cancelled" and booking(env, bk)["version"] == 2
    assert assert_audit(env, "request.proof_finalized", req)["errorCode"] == "stale_version"


@pytest.mark.parametrize("overlap", [False, True])
def test_r09_concurrent_reschedules_create_one_successor(env, monkeypatch, overlap):
    if overlap:
        enable_test_overlap(env)
        offers = two_hour_offers(env)
        bk = make_booking(env, "old", offered=offers[9])["data"]["bookingId"]
    else:
        offers = {hour: offer(env, hour=hour) for hour in (11, 12)}
        bk = make_booking(env, "old")["data"]["bookingId"]
    original = booking(env, bk)
    new_hours = (10, 11) if overlap else (11, 12)
    tasks = [prepare_reschedule(env, bk, f"move-{hour}", offers[hour]) for hour in new_hours]
    barrier = Barrier(2)
    verify = env.verifier.verify

    def simultaneous(presentation):
        barrier.wait(timeout=5)
        return verify(presentation)

    monkeypatch.setattr(env.verifier, "verify", simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        work = [pool.submit(submit, env, req, proof, key=req) for req, proof in tasks]
        results = [result.result(timeout=10) for result in work]
    assert {r.json()["businessStatus"] for r in results} == {"stale_version", "confirmed"}
    for (req, _), response in zip(tasks, results):
        if response.json()["businessStatus"] == "stale_version":
            assert_verified_failure(env, response, "stale_version", req)
        else:
            winner = check_result(response, "verified", "confirmed")["data"]["bookingId"]
    assert all_rows(env, "facility_bookings", "supersedes_booking_id = ?", (bk,)) == [booking(env, winner)]
    assert booking(env, bk) == {**original, "status": "superseded", "version": 2, "updated_at": utc_text(NOW)}
    for table in ("facility_booking_user_slots", "facility_exclusive_allocations"):
        active = all_rows(env, table)
        assert len(active) == (2 if overlap else 1) and {r["booking_id"] for r in active} == {winner}
    assert count(env, "facility_bookings") == 2


def test_r09_new_slot_rollback_after_partial_allocation(env):
    enable_test_overlap(env)
    renter_offers = two_hour_offers(env)
    seed_other(env)
    contender = offer(env, OTHER, 12)
    old = make_booking(env, "old", offered=renter_offers[9])["data"]["bookingId"]
    req, presentation = prepare_reschedule(env, old, "move", renter_offers[11])
    make_booking(env, "contender", user=OTHER, offered=contender)
    before = state(env)
    assert_verified_failure(env, submit(env, req, presentation), "slot_conflict", req)
    assert state(env) == before
    assert booking(env, old)["version"] == 1


def test_verified_reschedule_crossing_old_start_is_stale_but_late_submit_is_expired(env):
    bk = make_booking(env, "old", hour=9)["data"]["bookingId"]
    req, presentation = prepare_reschedule(env, bk, "move", offer(env, hour=11))
    late, late_proof = prepare_reschedule(env, bk, "late", offer(env, hour=12))
    before = state(env)
    env.verifier.block = True
    calls = env.verifier.calls
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(submit, env, req, presentation)
        try:
            assert env.verifier.entered.wait(5)
            env.clock.now += timedelta(seconds=30)
            error(submit(env, late, late_proof, key="late"), 410, "request_expired")
        finally:
            env.verifier.release.set()
        assert_verified_failure(env, work.result(timeout=5), "stale_version", req)
    assert env.verifier.calls == calls + 1 and state(env) == before
    assert read_request(env, late)["businessStatus"] == "expired"


def test_sweep_is_explicit_idempotent_and_preserves_terminal_history(env):
    first = make_booking(env, "cancelled", hour=9)["data"]["bookingId"]
    cancel = make_change(env, CANCEL, first, "cancel")["requestId"]
    check_result(consent(env, cancel, key="cancel"), "not_required", "completed", version=2)
    second = make_booking(env, "superseded", hour=10)["data"]["bookingId"]
    req, presentation = prepare_reschedule(env, second, "move", offer(env, hour=11))
    due = check_result(submit(env, req, presentation), "verified", "confirmed")["data"]["bookingId"]
    env.clock.now = datetime.fromisoformat(booking(env, due)["end_utc"])
    before = state(env)
    prior = booking(env, due)
    proof_count = count(env, "proof_requests")
    response = details(env, due)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    view = response.json()
    assert (view["status"], view["bookingVersion"], view["allowedActions"]) == ("completed", 1, [])
    assert state(env) == before and count(env, "proof_requests") == proof_count

    env.settings.zrent_enable_facilities = False
    assert env.svc.sweep_completed_facility_bookings() == [due]
    assert booking(env, due) == {
        **prior, "status": "completed", "version": 2, "updated_at": utc_text(env.clock.now),
    }
    assert [booking(env, bk) for bk in (first, second)] == [
        r for r in before["facility_bookings"] if r["booking_id"] in (first, second)
    ]
    assert not all_rows(env, "facility_exclusive_allocations")
    assert not all_rows(env, "facility_booking_user_slots")
    assert all_rows(env, "facility_booking_residence_links") == before["facility_booking_residence_links"]
    assert_projection(env, prior["start_utc"], 2, {(req, due, 2)})
    assert assert_audit(env, "booking.completed", req)["businessStatus"] == "completed"
    assert details(env, due).json()["calendarSyncStatus"] == "pending"
    after = state(env)
    assert env.svc.sweep_completed_facility_bookings(env.clock.now) == []
    assert state(env) == after and count(env, "proof_requests") == proof_count


def test_sweep_isolates_one_failed_cleanup_and_retries_it(env):
    first = make_booking(env, "first", hour=10)["data"]["bookingId"]
    second = make_booking(env, "second", hour=11)["data"]["bookingId"]
    early = booking(env, first)["start_utc"]
    env.clock.now = datetime.fromisoformat(booking(env, second)["end_utc"])
    with env.db.write_transaction() as conn:
        conn.execute(f"""
            CREATE TRIGGER d4_test_fail_one_cleanup BEFORE UPDATE ON facility_calendar_projections
            WHEN OLD.slot_start_utc = '{early}' BEGIN SELECT RAISE(ABORT, 'test outbox fault'); END
        """)
    original = booking(env, first)
    assert env.svc.sweep_completed_facility_bookings() == [second]
    assert booking(env, first) == original and booking(env, second)["status"] == "completed"
    assert [r["booking_id"] for r in all_rows(env, "facility_exclusive_allocations")] == [first]
    with env.db.write_transaction() as conn:
        conn.execute("DROP TRIGGER d4_test_fail_one_cleanup")
    assert env.svc.sweep_completed_facility_bookings() == [first]


def test_booking_detail_roles_switches_and_entry_window_are_read_only(env):
    initial = make_booking(env, "old")
    bk = initial["data"]["bookingId"]
    old = booking(env, bk)
    before = state(env)
    proof_count = count(env, "proof_requests")
    response = details(env, bk)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    owner = response.json()
    assert owner == {
        "ok": True, "contractVersion": initial["contractVersion"], "bookingId": bk, "bookingVersion": 1,
        "status": "confirmed", "calendarSyncStatus": "pending", "requestId": initial["requestId"],
        "slot": initial["data"]["slot"], "allowedActions": ["prepare_cancel", "prepare_reschedule"],
    }
    error(details(env, bk, OTHER), 404, "not_found_or_not_owned")
    error(details(env, "missing"), 404, "not_found_or_not_owned")
    error(details(env, bk, {}), 401, "unauthenticated")
    runtime = run(env, user=RENTER, session="detail-runtime")
    error(details(env, bk, runtime.agent), 401, "unauthenticated")
    env.settings.zrent_property_service_token = SecretStr(secrets.token_urlsafe(32))
    property_headers = {"X-ZRent-Property-Token": env.settings.zrent_property_service_token.get_secret_value()}
    property_view = details(env, bk, property_headers)
    assert property_view.status_code == 200
    assert property_view.json() == {k: v for k, v in owner.items() if k not in {"requestId", "allowedActions"}}
    error(details(env, "missing", property_headers), 404, "not_found_or_not_owned")
    error(details(env, bk, {"X-ZRent-Property-Token": secrets.token_urlsafe(32)}), 401, "unauthenticated")
    with pytest.raises(business_service.DomainError, match="Booking not found") as exc:
        env.svc.get_facility_booking(caller=PropertyCaller("another-community", ""), booking_id=bk)
    assert exc.value.status_code == 404

    env.settings.zrent_enable_facilities = False
    assert details(env, bk).json()["allowedActions"] == ["prepare_cancel"]
    env.settings.zrent_enable_facilities = True
    start = datetime.fromisoformat(old["start_utc"])
    env.clock.now = start - timedelta(minutes=10, milliseconds=1)
    env.settings.zrent_enable_site_access = True
    assert details(env, bk).json()["allowedActions"] == ["prepare_cancel", "prepare_reschedule"]
    env.clock.now = start - timedelta(minutes=10)
    assert details(env, bk).json()["allowedActions"] == ["prepare_cancel", "prepare_reschedule"]
    with env.db.read() as conn:
        occupancy = conn.execute("""
            SELECT o.occupancy_id, o.version FROM occupancies o
            JOIN facility_booking_residence_links link USING (occupancy_id) WHERE link.booking_id = ?
        """, (bk,)).fetchone()
    verified = env.client.post(
        f"/api/property/occupancies/{occupancy['occupancy_id']}/verify-residence-holder",
        headers=property_headers, json={"expectedVersion": occupancy["version"], "bookingId": bk},
    )
    assert verified.status_code == 200, verified.text
    assert details(env, bk).json()["allowedActions"] == ["prepare_cancel", "prepare_reschedule", "start_entry"]
    env.clock.now = start
    assert details(env, bk).json()["allowedActions"] == ["start_entry"]
    env.settings.zrent_enable_facilities = False
    assert details(env, bk).json()["allowedActions"] == []
    env.settings.zrent_enable_facilities = True
    env.settings.zrent_enable_site_access = False
    assert details(env, bk).json()["allowedActions"] == []
    env.clock.now = datetime.fromisoformat(old["end_utc"])
    env.settings.zrent_enable_site_access = True
    ended = details(env, bk).json()
    assert (ended["status"], ended["bookingVersion"], ended["allowedActions"]) == ("completed", 1, [])
    assert not all_rows(env, "facility_entry_challenges")
    assert not all_rows(env, "facility_entry_events")
    assert state(env) == before and count(env, "proof_requests") == proof_count


def test_booking_detail_uses_current_version_projection_and_property_has_no_successor(env):
    first = make_booking(env, "old")
    bk = first["data"]["bookingId"]
    env.settings.zrent_property_service_token = SecretStr(secrets.token_urlsafe(32))
    property_headers = {"X-ZRent-Property-Token": env.settings.zrent_property_service_token.get_secret_value()}
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE facility_calendar_projections SET applied_version = desired_version")
    assert details(env, bk).json()["calendarSyncStatus"] == "synced"
    req, proof = prepare_reschedule(env, bk, "move", offer(env, hour=11))
    nxt = check_result(submit(env, req, proof), "verified", "confirmed")["data"]["bookingId"]
    old = details(env, bk).json()
    assert (old["status"], old["allowedActions"], old["replacementBookingId"], old["calendarSyncStatus"]) == (
        "superseded", [], nxt, "pending",
    )
    assert "replacementBookingId" not in details(env, bk, property_headers).json()
    assert details(env, nxt).json()["status"] == "confirmed"
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE facility_calendar_sync_jobs SET status = 'retrying' WHERE projection_version = 2")
    assert details(env, bk).json()["calendarSyncStatus"] == "retrying"
    cancel = make_change(env, CANCEL, nxt, "cancel")["requestId"]
    check_result(consent(env, cancel, key="cancel"), "not_required", "completed", version=2)
    ended = details(env, nxt).json()
    assert (ended["status"], ended["allowedActions"], ended["bookingVersion"], ended["calendarSyncStatus"]) == (
        "cancelled", [], 2, "pending",
    )


def test_cross_session_reads_restore_both_outcomes_and_enforce_ownership(env):
    bk = make_booking(env, "old")["data"]["bookingId"]
    req, proof = prepare_reschedule(env, bk, "move", offer(env, hour=11))
    result = check_result(submit(env, req, proof), "verified", "confirmed")
    nxt = result["data"]["bookingId"]
    cancel = make_change(env, CANCEL, nxt, "cancel")["requestId"]
    final = check_result(consent(env, cancel, key="cancel"), "not_required", "completed", version=2)
    run(env, user=RENTER, session="previous", msg="one")
    new_session = run(env, user=RENTER, session="new", msg="two")
    other_session = run(env, user=OTHER, session="other", msg="three")
    for rid, expected in ((req, result), (cancel, final)):
        current = read_request(env, rid, new_session.agent)
        assert current["version"] == expected["version"] and current["data"]["bookingId"] == nxt
        assert current["data"]["bookingVersion"] == details(env, nxt).json()["bookingVersion"]
        error(env.client.get(path(rid), headers=other_session.agent), 404, "not_found_or_not_owned")
        error(consent(env, rid, user=OTHER, key="cross"), 404, "not_found_or_not_owned")

    response = env.client.get("/api/requests", params=[("type", CANCEL), ("type", RESCHEDULE)], headers=new_session.agent)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    items = {item["requestId"]: item for item in response.json()["items"]}
    assert set(items) == {req, cancel}
    assert all(item["bookingId"] == nxt and item["bookingVersion"] == 2 for item in items.values())
    assert items[req]["oldBooking"]["bookingId"] == bk
    error(change(env, CANCEL, nxt, "wrong-user", user=OTHER, extra={
        "userId": RENTER["X-ZRent-User-Id"], "sessionId": "new",
    }), 422, "invalid_input")
    error(details(env, nxt, OTHER), 404, "not_found_or_not_owned")


@pytest.mark.parametrize("name,action", [("cancel_facility_booking", CANCEL),
                                        ("reschedule_facility_booking", RESCHEDULE)])
def test_backend_tool_accepts_only_one_draft_and_recovers_original_operation(env, name, action):
    bk = make_booking(env, "old")["data"]["bookingId"]
    info = run(env, user=RENTER, session=f"run-{action}")
    args = {"bookingId": bk, "expectedVersion": 1}
    if action == RESCHEDULE:
        args["slotOfferId"] = offer(env, hour=11)
    assert name in get_args(FacilityToolName) and DRAFT_TOOLS[name][0] == action
    overlay = Path(__file__).resolve().parents[2] / "agent/vendor/opencode-overlay/packages/core/src/zrent/plugin.ts"
    registry_line = next(line for line in overlay.read_text(encoding="utf-8").splitlines()
                         if line.startswith("const FACILITY_TOOLS ="))
    assert name not in registry_line

    before = state(env)
    error(tool(env, info, name, {**args, "sessionId": "spoof"}), 422, "invalid_input")
    result = tool(env, info, name, args)
    assert result.status_code == 200 and result.json()["action"] == action
    original = result.json()["requestId"]
    assert result.json()["businessStatus"] == "awaiting_confirmation"
    assert tool(env, info, name, args, call="replay").json() == result.json()
    error(tool(env, info, "cancel_facility_booking", {"bookingId": bk, "expectedVersion": 2}, call="different"),
          409, "tool_batch_conflict")
    caller = CallerContext("renter", RENTER["X-ZRent-User-Id"], "renter-read", env.settings.zrent_default_agent_profile_id)
    assert env.svc.run_facility_draft(caller, info.id) == (True, original)
    assert state(env) == before and count(env, "proof_requests") == 1
    error(consent(env, original, user=info.agent), 403, "permission_denied")


def test_reschedule_proof_replay_requires_saved_result_and_excludes_private_material(env):
    bk = make_booking(env, "old")["data"]["bookingId"]
    req, proof = prepare_reschedule(env, bk, "move", offer(env, hour=11))
    result = check_result(submit(env, req, proof), "verified", "confirmed")
    encoded = json.dumps(result)
    assert not set(("holder", "buildingId", "wallet", "blockHash", "occupancyId", "roomId")).intersection(
        json.loads(by_request(env, "requests", req)["receipt_json"])
    )
    assert all(label not in encoded for label in ("buildingId", "walletAddress", "holderKey", "roomId"))
    assert proof["presentationContext"] not in encoded and proof["testWalletProof"] not in encoded
    with env.db.write_transaction() as conn:
        changed = conn.execute("""
            UPDATE operations SET result_json = NULL
            WHERE resource_id = ? AND action = 'facility_presentation' AND status = 'committed'
        """, (req,))
        assert changed.rowcount == 1
    before, calls = state(env), env.verifier.calls
    error(submit(env, req, proof), 503, "operation_outcome_unknown")
    assert state(env) == before and env.verifier.calls == calls
    assert read_request(env, req) == result
    assert "只会更紧、不会放宽" in Path(business_service.__file__).read_text(encoding="utf-8")


def test_reschedule_wallet_outcomes_do_not_cancel_old_booking(env):
    bk = make_booking(env, "old")["data"]["bookingId"]
    req, _ = prepare_reschedule(env, bk, "move", offer(env, hour=11))
    before = state(env)
    first = check_result(submit(env, req, outcome="user_cancelled"), "user_cancelled", "awaiting_proof", version=3)
    assert first["nextAction"] == "open_wallet" and by_request(env, "proof_requests", req)["consumed_at"] is None
    check_result(submit(env, req, key="no-proof", outcome="proof_not_obtained"), "proof_not_obtained", "failed")
    assert by_request(env, "proof_requests", req)["consumed_at"]
    assert by_request(env, "requests", req)["receipt_json"] is None and state(env) == before


def test_capacity_release_inconsistency_rolls_back_cancellation(env):
    enable_test_overlap(env, capacity=True)
    bk = make_booking(env, "old")["data"]["bookingId"]
    req = make_change(env, CANCEL, bk, "cancel")["requestId"]
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE facility_capacity_slots SET reserved = 0")
    before = state(env)
    error(consent(env, req), 503, "operation_outcome_unknown")
    assert state(env) == before
    assert not all_rows(env, "consents", "request_id = ?", (req,))
    assert not all_rows(env, "operations", "resource_id = ? AND action = 'consent'", (req,))
    assert (read_request(env, req)["version"], booking(env, bk)["status"]) == (1, "confirmed")


def test_d4_keeps_unmapped_calendar_fail_closed(env):
    bk = make_booking(env, "old")["data"]["bookingId"]
    env.svc.facility_queries.calendar_map.clear()
    cal_calls = tuple(env.fake.calls)
    resource = row(env, "facility_resources", where="resource_id = ?", args=(SOCCER,))
    assert resource["calendar_id"] == SOCCER_CALENDAR_ID and resource["enabled"] == 1
    error(query(env), 503, "availability_unknown")
    req = make_change(env, CANCEL, bk, "cancel")["requestId"]
    check_result(consent(env, req), "not_required", "completed", version=2)
    assert tuple(env.fake.calls) == cal_calls
    assert_projection(env, booking(env, bk)["start_utc"], 2, {(req, bk, 2)})


def test_r09_partially_overlapping_reschedules_with_different_old_bookings(env, monkeypatch):
    enable_test_overlap(env)
    seed_other(env)
    a_offers, b_offers = two_hour_offers(env), two_hour_offers(env, OTHER)
    b_old_offer = offer(env, OTHER, 12)
    a_old_id = make_booking(env, "a-old", hour=9)["data"]["bookingId"]
    b_old_id = make_booking(env, "b-old", user=OTHER, offered=b_old_offer)["data"]["bookingId"]
    a = prepare_reschedule(env, a_old_id, "a-move", a_offers[10])
    b = prepare_reschedule(env, b_old_id, "b-move", b_offers[11], user=OTHER)
    before = [booking(env, old_id) for old_id in (a_old_id, b_old_id)]
    barrier = Barrier(2)
    verify = env.verifier.verify

    def simultaneous(presentation):
        barrier.wait(timeout=5)
        return verify(presentation)

    monkeypatch.setattr(env.verifier, "verify", simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        work = [pool.submit(submit, env, req, proof, user=user, key=req)
                for (req, proof), user in zip((a, b), (RENTER, OTHER))]
        results = [response.result(timeout=10) for response in work]
    assert {response.json()["businessStatus"] for response in results} == {"confirmed", "slot_conflict"}
    for response, (request_id, _), old in zip(results, (a, b), before):
        if response.json()["businessStatus"] == "slot_conflict":
            assert_verified_failure(env, response, "slot_conflict", request_id)
            loser = old["booking_id"]
            assert booking(env, loser) == old
        else:
            validated = check_result(response, "verified", "confirmed")
            winner = validated["data"]["bookingId"]
            assert booking(env, old["booking_id"])["status"] == "superseded"
    expected_counts = {winner: 2, loser: 1}
    for table in ("facility_exclusive_allocations", "facility_booking_user_slots"):
        active = all_rows(env, table)
        assert len(active) == 3 and {r["booking_id"] for r in active} == set(expected_counts)
        assert all(sum(r["booking_id"] == bid for r in active) == n for bid, n in expected_counts.items())
    assert count(env, "facility_bookings") == 3


def test_reschedule_rechecks_residence_before_consuming_or_replacing(env):
    bk = make_booking(env, "old")["data"]["bookingId"]
    req, presentation = prepare_reschedule(env, bk, "move", offer(env, hour=11))
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE occupancies SET revoked_at = ?", (utc_text(NOW),))
    before = state(env)
    error(env.client.get(path(req, "proof-request"), headers=RENTER), 422, "residence_required")
    error(submit(env, req, presentation), 422, "residence_required")
    assert env.verifier.calls == 1 and state(env) == before
    proof = by_request(env, "proof_requests", req)
    assert proof["consumed_at"] is None and proof["attempt_id"] is None
