import json
import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from app.business.facility_capacity import claim_capacity_slot
from app.business.facility_contracts import FacilityBlackoutCreate, FacilityCatalogResponse
from app.business.facility_time import utc_text
from app.business.service import DomainError, PropertyCaller
from app.db import database
from app.db.facilities import FACILITY_SCHEMA_SQL, MEMBER_TABLE_SQL, RESOURCE_TABLE_SQL, SOCCER_CALENDAR_ID
from test_facilities_d2 import NOW, SOCCER, draft, error, query
from test_facilities_d3 import (
    by_request, check_result, consent, count, env, proof_request, read_request, row, seed_other, submit, wallet,
)
from test_facilities_d4 import (
    CANCEL, all_rows, assert_verified_failure, booking, details, make_booking, make_change, prepare_reschedule, state,
)
from test_parking_reviews import (
    HOLDER_KEY, OTHER, PUBLIC_URL, RENTER, draft_review, parking, publish, seed_residence,
)


BOARD = "board-game-room-1"
GYM = "gym-pool-1"
POOL = "pool-lane-access-1"
AT_9 = "2026-12-04T09:00:00-05:00"
AT_10 = "2026-12-04T10:00:00-05:00"
AT_11 = "2026-12-04T11:00:00-05:00"
AT_12 = "2026-12-04T12:00:00-05:00"
AT_13 = "2026-12-04T13:00:00-05:00"


def mark_mapped(env, *resources):
    # The MockTransport only needs presence and uniqueness; there are no test Calendar IDs.
    env.svc.facility_queries.calendar_map.update({resource: object() for resource in resources})


def request_slots(env, facility, *, start=AT_10, end=AT_13, duration=60, user=RENTER, mode=None):
    body = {
        "facilityIds": [facility] if isinstance(facility, str) else facility,
        "timeMin": start, "timeMax": end, "durationMinutes": duration,
    }
    if mode is not None:
        body["preferences"] = {"courtMode": mode}
    return query(env, body, headers=user)


def slots(env, facility, **kwargs):
    response = request_slots(env, facility, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def offer_id(items, resource, start=AT_10):
    return next(item["slotOfferId"] for item in items
                if item["resourceId"] == resource and datetime.fromisoformat(item["startAt"]) == datetime.fromisoformat(start))


def authorize_offer(env, offered, key, user=RENTER):
    response = draft(env, offered, key + "-draft", user)
    assert response.status_code == 201, response.text
    req = response.json()["requestId"]
    check_result(consent(env, req, user=user, key=key + "-consent"), "awaiting_proof", "awaiting_proof", version=2)
    return req, wallet(env, proof_request(env, req, user), user=user)


def cancel(env, booking_id, key, user=RENTER):
    req = make_change(env, CANCEL, booking_id, key + "-draft", user=user)["requestId"]
    check_result(consent(env, req, user=user, key=key + "-consent"), "not_required", "completed", version=2)


def utc_key(local_time):
    return utc_text(datetime.fromisoformat(local_time))


def inventory(env, resource, start=AT_10):
    return row(env, "facility_capacity_slots", where="resource_id = ? AND slot_start_utc = ?",
               args=(resource, utc_key(start)))


def seed_capacity_bookings(env, facility, resource, capacity, reserved):
    stamp = utc_text(NOW)
    start, end = utc_key(AT_10), utc_key(AT_11)
    with env.db.write_transaction() as conn:
        for index in range(reserved):
            req, booking_id, user = (f"seed-{kind}-{index}" for kind in ("req", "booking", "user"))
            conn.execute("""
                INSERT INTO requests (
                    request_id, user_id, agent_profile_id, action, target_json, policy_snapshot_json,
                    proof_status, business_status, wait_reason, next_action, expires_at, created_at, updated_at
                ) VALUES (?, ?, 'fixture', 'facility_booking', '{}', '{}', 'verified', 'confirmed', 'none', 'none', ?, ?, ?)
            """, (req, user, start, stamp, stamp))
            conn.execute("""
                INSERT INTO facility_bookings (
                    booking_id, request_id, user_id, facility_id, selected_resource_id, atomic_resource_ids_json,
                    start_utc, end_utc, timezone, status, quantity, version, rule_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'America/New_York', 'confirmed', 1, 1, 1, ?, ?)
            """, (booking_id, req, user, facility, resource, json.dumps([resource]), start, end, stamp, stamp))
            conn.execute("INSERT INTO facility_booking_user_slots VALUES (?, ?, ?, ?)", (user, facility, start, booking_id))
            claim_capacity_slot(conn, resource_id=resource, slot_start_utc=start, booking_id=booking_id,
                                capacity=capacity, current_rule_version=1, frozen_rule_version=1)


@pytest.mark.parametrize(("facility", "resource", "capacity"), [("gym", GYM, 15), ("pool", POOL, 30)])
def test_r07_capacity_last_place_and_candidate_remaining(env, monkeypatch, facility, resource, capacity):
    mark_mapped(env, resource)
    seed_other(env)
    seed_capacity_bookings(env, facility, resource, capacity, capacity - 1)
    contenders = []
    for user, key in ((RENTER, "a"), (OTHER, "b")):
        options = slots(env, facility, user=user)
        assert [slot["remaining"] for slot in options] == [1, capacity, capacity]
        offered = offer_id(options, resource)
        assert row(env, "facility_slot_offers", where="offer_id = ?", args=(offered,))["remaining_snapshot"] == 1
        contenders.append((user, *authorize_offer(env, offered, key, user),
                           authorize_offer(env, offered, key + "-repeat", user)))

    verify = env.verifier.verify

    def assert_both_verifying():
        for _, req, _, _ in contenders:
            current = by_request(env, "requests", req)
            assert (current["proof_status"], current["business_status"]) == ("verifying", "processing")
        assert inventory(env, resource)["reserved"] == capacity - 1

    barrier = Barrier(2, action=assert_both_verifying, timeout=10)

    def verify_together(presentation):
        barrier.wait()
        return verify(presentation)

    with monkeypatch.context() as isolated:
        isolated.setattr(env.verifier, "verify", verify_together)
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(submit, env, req, proof, user=user, key=req)
                    for user, req, proof, _ in contenders]
            responses = [job.result(timeout=15) for job in jobs]

    assert sorted(response.json()["businessStatus"] for response in responses) == ["confirmed", "slot_conflict"]
    for (user, req, proof, duplicate), response in zip(contenders, responses):
        if response.json()["businessStatus"] == "slot_conflict":
            assert_verified_failure(env, response, "slot_conflict", req)
            continue
        check_result(response, "verified", "confirmed")
        error(submit(env, req, proof, user=user, key="new-proof-operation"), 409, "challenge_already_consumed")
        repeat, repeat_proof = duplicate
        assert_verified_failure(env, submit(env, repeat, repeat_proof, user=user), "slot_conflict", repeat)
        options = slots(env, facility, user=user)
        assert [(item["startAt"], item["remaining"]) for item in options] == [
            ("2026-12-04T11:00:00.000-05:00", capacity), ("2026-12-04T12:00:00.000-05:00", capacity),
        ]
    assert inventory(env, resource)["reserved"] == capacity
    assert count(env, "facility_capacity_allocations") == count(env, "facility_bookings") == capacity
    discrepancy = all_rows(env, "audit_events", "event_type = 'facility.calendar_discrepancy'")
    assert any(json.loads(event["metadata_json"])["startAt"] == utc_key(AT_10) for event in discrepancy)


def test_same_renter_cannot_reserve_twice_when_capacity_is_available(env):
    mark_mapped(env, GYM)
    options = slots(env, "gym")
    target = offer_id(options, GYM)
    req, proof = authorize_offer(env, target, "duplicate")
    make_booking(env, "first", offered=target)
    assert_verified_failure(env, submit(env, req, proof), "slot_conflict", req)
    assert inventory(env, GYM)["reserved"] == 1
    assert slots(env, "gym")[0]["remaining"] == 14
    make_booking(env, "adjacent", offered=offer_id(options, GYM, AT_11))
    assert inventory(env, GYM, AT_11)["reserved"] == 1


@pytest.mark.parametrize("first", ["full", "half"])
def test_r08_full_and_half_courts_compete_without_partial_allocations(env, monkeypatch, first):
    mark_mapped(env, "basketball-1-left", "basketball-1-right", "basketball-2-left", "basketball-2-right")
    seed_other(env)
    full = offer_id(slots(env, "basketball", mode="full"), "basketball-full-1")
    half = offer_id(slots(env, "basketball", mode="half", user=OTHER), "basketball-1-right")
    tasks = {
        "full": (RENTER, *authorize_offer(env, full, "full")),
        "half": (OTHER, *authorize_offer(env, half, "half", OTHER)),
    }
    proofs = {value[2]["presentationContext"]: mode for mode, value in tasks.items()}
    entered = {mode: Event() for mode in tasks}
    release = {mode: Event() for mode in tasks}
    verify = env.verifier.verify

    def hold_verifier(presentation):
        mode = proofs[presentation["presentationContext"]]
        entered[mode].set()
        assert release[mode].wait(10)
        return verify(presentation)

    second = "half" if first == "full" else "full"
    with monkeypatch.context() as isolated:
        isolated.setattr(env.verifier, "verify", hold_verifier)
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = {mode: pool.submit(submit, env, req, proof, user=user, key=mode)
                    for mode, (user, req, proof) in tasks.items()}
            try:
                assert all(event.wait(10) for event in entered.values())
                release[first].set()
                check_result(jobs[first].result(timeout=10), "verified", "confirmed")
                after_winner = state(env)
                release[second].set()
                assert_verified_failure(env, jobs[second].result(timeout=10), "slot_conflict", tasks[second][1])
            finally:
                for event in release.values():
                    event.set()
    assert state(env) == after_winner
    occupied = all_rows(env, "facility_exclusive_allocations", "slot_start_utc = ?", (utc_key(AT_10),))
    expected = ["basketball-1-left", "basketball-1-right"] if first == "full" else ["basketball-1-right"]
    assert [item["resource_id"] for item in occupied] == expected
    available = [item for item in slots(env, "basketball") if item["startAt"].startswith("2026-12-04T10:")]
    assert all(item["remaining"] == 1 for item in available)
    assert [item["resourceId"] for item in available] == (
        ["basketball-2-left", "basketball-2-right", "basketball-full-2"] if first == "full"
        else ["basketball-1-left", "basketball-2-left", "basketball-2-right", "basketball-full-2"]
    )
    if first == "half":
        make_booking(env, "left", offered=offer_id(available, "basketball-1-left"))
    else:
        other_group = slots(env, "basketball", user=OTHER)
        make_booking(env, "other-full", user=OTHER, offered=offer_id(other_group, "basketball-full-2"))
    make_booking(env, "next-hour", offered=offer_id(slots(env, "basketball"), "basketball-full-1", AT_11))


def test_r08_second_board_game_hour_conflict_rolls_back_then_rebooks(env):
    mark_mapped(env, BOARD)
    seed_other(env)
    req, proof = authorize_offer(env, offer_id(slots(env, "board_game_room", duration=120), BOARD), "two-hours")
    second = make_booking(env, "second", user=OTHER, offered=offer_id(
        slots(env, "board_game_room", user=OTHER), BOARD, AT_11,
    ))
    before = state(env)
    assert_verified_failure(env, submit(env, req, proof), "slot_conflict", req)
    assert state(env) == before
    assert slots(env, "board_game_room", duration=120) == []
    assert offer_id(slots(env, "board_game_room"), BOARD)
    cancel(env, second["data"]["bookingId"], "remove-conflict", OTHER)
    result = make_booking(env, "two-hours-retry", offered=offer_id(slots(env, "board_game_room", duration=120), BOARD))
    assert [slot["slot_start_utc"] for slot in all_rows(env, "facility_exclusive_allocations", "booking_id = ?",
                                                       (result["data"]["bookingId"],))] == [utc_key(AT_10), utc_key(AT_11)]


def test_r08_book_two_hours_across_midnight_and_accept_only_supported_facilities(env):
    mark_mapped(env, BOARD)
    error(request_slots(env, "soccer", duration=120), 422, "invalid_input")
    start, end = "2026-12-04T23:00:00-05:00", "2026-12-05T01:00:00-05:00"
    result = slots(env, ["soccer", "board_game_room"], start=start, end=end, duration=120)
    assert [(item["facilityId"], item["endAt"]) for item in result] == [
        ("board_game_room", "2026-12-05T01:00:00.000-05:00"),
    ]
    booked = make_booking(env, "midnight", offered=offer_id(result, BOARD, start))
    assert booked["data"]["slot"]["endAt"] == "2026-12-05T01:00:00.000-05:00"


@pytest.mark.parametrize("duration", [60, 120])
def test_r11_spring_forward_rejects_missing_and_wrong_offset_hours(env, duration):
    env.clock.now = datetime.fromisoformat("2027-03-14T04:00:00+00:00")
    seed_residence(env.client, room_id="B02", holder_key=HOLDER_KEY, suffix="spring")
    mark_mapped(env, BOARD)
    for invalid in ("2027-03-14T02:00:00-05:00", "2027-03-14T03:00:00-05:00"):
        error(request_slots(env, "board_game_room", start=invalid, end="2027-03-14T06:00:00-04:00"),
              422, "invalid_input")
    start, limit = "2027-03-14T01:00:00-05:00", "2027-03-14T05:00:00-04:00"
    options = slots(env, "board_game_room", start=start, end=limit, duration=duration)
    assert options[0]["startAt"] == "2027-03-14T01:00:00.000-05:00"
    expected_end = f"2027-03-14T0{3 if duration == 60 else 4}:00:00.000-04:00"
    assert options[0]["endAt"] == expected_end
    assert datetime.fromisoformat(expected_end) - datetime.fromisoformat(start) == timedelta(minutes=duration)
    result = make_booking(env, "spring", offered=offer_id(options, BOARD, start))
    assert len(all_rows(env, "facility_exclusive_allocations", "booking_id = ?", (result["data"]["bookingId"],))) == duration // 60


def test_r11_both_fall_back_hours_book_independently_and_closing_is_exclusive(env):
    env.clock.now = datetime.fromisoformat("2027-11-07T03:00:00+00:00")
    seed_residence(env.client, room_id="B02", holder_key=HOLDER_KEY, suffix="fall")
    mark_mapped(env, BOARD, "tennis-court-1", "tennis-court-2")
    first, second, end = "2027-11-07T01:00:00-04:00", "2027-11-07T01:00:00-05:00", "2027-11-07T02:00:00-05:00"
    options = slots(env, "board_game_room", start=first, end=end)
    assert [item["startAt"] for item in options] == ["2027-11-07T01:00:00.000-04:00", "2027-11-07T01:00:00.000-05:00"]
    assert options[0]["endAt"] == options[1]["startAt"]
    for index, local in enumerate((first, second)):
        make_booking(env, f"fold-{index}", offered=offer_id(options, BOARD, local))
    assert [item["slot_start_utc"] for item in all_rows(env, "facility_exclusive_allocations")] == [
        "2027-11-07T05:00:00.000Z", "2027-11-07T06:00:00.000Z",
    ]
    tennis = slots(env, "tennis", start="2027-11-07T18:00:00-05:00", end="2027-11-07T21:00:00-05:00")
    assert [item["startAt"][11:16] for item in tennis] == ["18:00", "18:00", "19:00", "19:00"]
    assert tennis[-1]["endAt"] == "2027-11-07T20:00:00.000-05:00"
    assert slots(env, "tennis", start="2027-11-07T20:00:00-05:00", end="2027-11-07T21:00:00-05:00") == []


@pytest.fixture
def property_headers(env):
    env.settings.zrent_property_service_token = SecretStr(secrets.token_urlsafe(32))
    return {"X-ZRent-Property-Token": env.settings.zrent_property_service_token.get_secret_value()}


def property_post(env, headers, facility, operation, key, body):
    return env.client.post(f"/api/property/facilities/{facility}/{operation}",
                           headers={**headers, "Idempotency-Key": key}, json=body)


def blackout_body(version, resource=None, *, start=AT_10, end=AT_11):
    return {"expectedRuleVersion": version, "resourceId": resource, "startAt": start, "endAt": end}


def current_version(env, facility):
    return row(env, "facilities", where="facility_id = ?", args=(facility,))["current_rule_version"]


def test_resource_and_whole_facility_blackouts_filter_candidates_and_block_inflight_proofs(env, property_headers):
    mark_mapped(env, "basketball-1-left", "basketball-1-right", "basketball-2-left", "basketball-2-right")
    baseline = slots(env, "basketball", end=AT_11)
    req, proof = authorize_offer(env, offer_id(baseline, "basketball-full-1"), "blackout-affected")
    body = blackout_body(1, "basketball-1-right")
    create = property_post(env, property_headers, "basketball", "blackouts", "create", body)
    assert create.status_code == 200, create.text
    active = create.json()
    assert (active["status"], active["version"], active["ruleVersion"]) == ("active", 1, 2)
    assert property_post(env, property_headers, "basketball", "blackouts", "create", body).json() == active
    error(property_post(env, property_headers, "basketball", "blackouts", "create", {**body, "endAt": AT_12}),
          409, "idempotency_conflict")
    error(property_post(env, property_headers, "basketball", "blackouts", "duplicate", {**body, "expectedRuleVersion": 2}),
          409, "slot_conflict")
    assert {item["resourceId"] for item in slots(env, "basketball", end=AT_11)} == {
        "basketball-1-left", "basketball-2-left", "basketball-2-right", "basketball-full-2",
    }
    error(draft(env, offer_id(baseline, "basketball-full-1"), "stale-offer", RENTER), 409, "slot_conflict")
    assert_verified_failure(env, submit(env, req, proof), "slot_conflict", req)
    assert count(env, "facility_bookings") == 0
    assert current_version(env, "basketball") == 2

    lifting = f"blackouts/{active['blackoutId']}/lift"
    error(property_post(env, property_headers, "basketball", lifting, "stale", {
        "expectedRuleVersion": 2, "expectedVersion": 2,
    }), 409, "stale_version")
    lift_body = {"expectedRuleVersion": 2, "expectedVersion": 1}
    lifted = property_post(env, property_headers, "basketball", lifting, "lift", lift_body)
    assert lifted.status_code == 200, lifted.text
    assert (lifted.json()["status"], lifted.json()["version"], lifted.json()["ruleVersion"]) == ("lifted", 2, 3)
    assert property_post(env, property_headers, "basketball", lifting, "lift", lift_body).json() == lifted.json()
    assert slots(env, "basketball", end=AT_11, mode="full")[0]["ruleVersion"] == 3
    assert read_request(env, req)["businessStatus"] == "slot_conflict"
    assert count(env, "facility_bookings") == 0

    whole = property_post(env, property_headers, "basketball", "blackouts", "whole", blackout_body(3))
    assert whole.status_code == 200, whole.text
    assert slots(env, "basketball", end=AT_11) == []
    error(property_post(env, property_headers, "basketball", "blackouts", "whole-duplicate", blackout_body(4)),
          409, "slot_conflict")
    catalog = env.client.get("/api/facilities", headers=RENTER).json()
    basketball = next(item for item in catalog["items"] if item["facilityId"] == "basketball")
    assert basketball["ruleVersion"] == 4
    assert [item["resourceId"] for item in basketball["blackouts"]] == [None]
    assert len(all_rows(env, "facility_calendar_projections")) == 4
    assert len(all_rows(env, "facility_calendar_sync_jobs")) == 6
    assert count(env, "facility_calendar_sync_links") == 0


def test_lifting_blackout_does_not_restore_cancelled_bookings_or_old_requests(env, property_headers):
    mark_mapped(env, BOARD)
    original = make_booking(env, "original", offered=offer_id(slots(env, "board_game_room"), BOARD))
    original_id = original["data"]["bookingId"]
    cancel(env, original_id, "cancel")
    blocked = property_post(env, property_headers, "board_game_room", "blackouts", "block", blackout_body(1, BOARD))
    assert blocked.status_code == 200, blocked.text
    path = f"blackouts/{blocked.json()['blackoutId']}/lift"
    lifted = property_post(env, property_headers, "board_game_room", path, "lift",
                           {"expectedVersion": 1, "expectedRuleVersion": 2})
    assert lifted.status_code == 200, lifted.text
    assert booking(env, original_id)["status"] == "cancelled"
    assert count(env, "facility_exclusive_allocations") == 0
    renewed = make_booking(env, "renewed", offered=offer_id(slots(env, "board_game_room"), BOARD))
    assert renewed["data"]["bookingId"] != original_id


def test_blackout_on_composite_only_preserves_half_court_options(env, property_headers):
    mark_mapped(env, "basketball-1-left", "basketball-1-right", "basketball-2-left", "basketball-2-right")
    response = property_post(env, property_headers, "basketball", "blackouts", "full-only",
                             blackout_body(1, "basketball-full-1"))
    assert response.status_code == 200, response.text
    assert [item["resourceId"] for item in slots(env, "basketball", end=AT_11, mode="full")] == ["basketball-full-2"]
    assert len(slots(env, "basketball", end=AT_11, mode="half")) == 4
    assert count(env, "facility_calendar_projections") == 0


def test_inflight_reschedule_rechecks_new_blackout_and_keeps_old_booking(env, property_headers):
    mark_mapped(env, BOARD)
    options = slots(env, "board_game_room", duration=120)
    old = make_booking(env, "old", offered=offer_id(options, BOARD))["data"]["bookingId"]
    req, proof = prepare_reschedule(env, old, "move", offer_id(options, BOARD, AT_11))
    response = property_post(env, property_headers, "board_game_room", "blackouts", "block-last",
                             blackout_body(1, BOARD, start=AT_12, end=AT_13))
    assert response.status_code == 200, response.text
    previous = state(env)
    assert_verified_failure(env, submit(env, req, proof), "slot_conflict", req)
    assert state(env) == previous
    assert (booking(env, old)["status"], booking(env, old)["version"]) == ("confirmed", 1)


def test_reschedule_from_full_to_half_transfers_one_atom_and_releases_the_other(env, property_headers):
    left, right = "basketball-1-left", "basketball-1-right"
    mark_mapped(env, left, right, "basketball-2-left", "basketball-2-right")
    options = slots(env, "basketball")
    old = make_booking(env, "full", offered=offer_id(options, "basketball-full-1"))["data"]["bookingId"]
    blocked = property_post(env, property_headers, "basketball", "blackouts", "protect", blackout_body(1, right))
    error(blocked, 409, "slot_conflict")
    req, proof = prepare_reschedule(env, old, "half", offer_id(options, left))
    moved = check_result(submit(env, req, proof), "verified", "confirmed")
    successor = moved["data"]["bookingId"]
    assert booking(env, old)["status"] == "superseded"
    assert booking(env, successor)["supersedes_booking_id"] == old
    assert [(item["resource_id"], item["booking_id"]) for item in all_rows(env, "facility_exclusive_allocations")] == [
        (left, successor),
    ]
    assert all_rows(env, "facility_booking_user_slots")[0]["booking_id"] == successor
    assert [item["desired_version"] for item in all_rows(env, "facility_calendar_projections")] == [2, 2]
    now_allowed = property_post(env, property_headers, "basketball", "blackouts", "protect", blackout_body(1, right))
    assert now_allowed.status_code == 200, now_allowed.text


def test_property_auth_scope_version_and_strict_input(env, property_headers):
    body = blackout_body(1)
    error(property_post(env, RENTER, "gym", "blackouts", "without-property", body), 403, "permission_denied")
    error(property_post(env, property_headers, "gym", "blackouts", "another-facility", blackout_body(1, POOL)),
          404, "not_found_or_not_owned")
    error(property_post(env, property_headers, "gym", "blackouts", "stale-rule", blackout_body(2)), 409, "stale_version")
    for invalid in (
        {**body, "startAt": "2026-12-04T10:01:00-05:00"},
        {**body, "startAt": "2026-12-04T10:00:00.0000001-05:00"},
        {**body, "endAt": AT_10},
        {**body, "startAt": "2026-12-04T10:00:00-04:00"},
        {**body, "unexpectedField": "untrusted"},
        {**body, "expectedRuleVersion": "1"},
    ):
        response = property_post(env, property_headers, "gym", "blackouts", "invalid", invalid)
        error(response, 422, "invalid_input")
        assert "unexpectedField" not in response.text
    error(env.client.post("/api/property/facilities/gym/blackouts", headers=property_headers, json=body),
          422, "invalid_input")
    with pytest.raises(DomainError) as denied:
        env.svc.change_facility_rule(PropertyCaller("another-property", "trace"), "gym", "other",
                                     FacilityBlackoutCreate.model_validate(body))
    assert (denied.value.status_code, denied.value.code) == (404, "not_found_or_not_owned")
    assert count(env, "facility_blackouts") == count(env, "operations") == 0


def test_rule_change_migrates_live_capacity_and_cancel_releases_old_version(env, property_headers):
    mark_mapped(env, GYM)
    seed_other(env)
    options = slots(env, "gym")
    old = make_booking(env, "old", offered=offer_id(options, GYM))["data"]["bookingId"]
    cancel_second = make_booking(env, "next", offered=offer_id(options, GYM, AT_11))["data"]["bookingId"]
    cancel(env, cancel_second, "make-generated-empty")
    other_options = slots(env, "gym", user=OTHER)
    old_request, proof = authorize_offer(env, offer_id(other_options, GYM), "old-rule", OTHER)
    body = {"expectedRuleVersion": 1, "resourceId": GYM, "capacity": 17}
    update = property_post(env, property_headers, "gym", "rules", "increase", body)
    assert update.status_code == 200, update.text
    assert (update.json()["capacity"], update.json()["ruleVersion"]) == (17, 2)
    assert property_post(env, property_headers, "gym", "rules", "increase", body).json() == update.json()
    assert current_version(env, "gym") == 2
    rules = all_rows(env, "facility_rule_versions", "facility_id = 'gym'")
    assert [json.loads(rule["resource_rules_json"])[GYM]["capacity"] for rule in rules] == [15, 17]
    assert [(r["capacity"], r["reserved"], r["rule_version"]) for r in all_rows(env, "facility_capacity_slots")] == [
        (17, 1, 2), (17, 0, 2),
    ]
    assert [item["remaining"] for item in slots(env, "gym")] == [16, 17, 17]
    assert booking(env, old)["rule_version"] == 1
    assert_verified_failure(env, submit(env, old_request, proof, user=OTHER), "slot_conflict", old_request)
    assert [r["desired_version"] for r in all_rows(env, "facility_calendar_projections")] == [2, 3]
    cancel(env, old, "cancel-old")
    assert inventory(env, GYM)["reserved"] == 0
    result = make_booking(env, "new-rule", offered=offer_id(slots(env, "gym"), GYM))
    assert result["data"]["slot"]["ruleVersion"] == 2
    assert inventory(env, GYM)["reserved"] == 1


def test_rule_writes_protect_confirmed_unfinished_bookings(env, property_headers):
    mark_mapped(env, GYM)
    seed_other(env)
    for user, key in ((RENTER, "a"), (OTHER, "b")):
        make_booking(env, key, user=user, offered=offer_id(slots(env, "gym", user=user), GYM))
    before = state(env)
    base = {"expectedRuleVersion": 1, "resourceId": GYM}
    for change in ({"capacity": 1}, {"enabled": False}):
        response = property_post(env, property_headers, "gym", "rules", "protect", {**base, **change})
        error(response, 409, "slot_conflict")
        assert "confirmed bookings" in response.json()["error"]["message"]
    error(property_post(env, property_headers, "gym", "blackouts", "protect", blackout_body(1)),
          409, "slot_conflict")
    error(property_post(env, property_headers, "gym", "rules", "no-zero", {**base, "capacity": 0}),
          422, "invalid_input")
    assert state(env) == before
    assert current_version(env, "gym") == 1 and count(env, "facility_blackouts") == 0
    with env.db.write_transaction() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE facility_capacity_slots SET capacity = 0")
    # A reduction that preserves every confirmation can be applied.
    fitted = property_post(env, property_headers, "gym", "rules", "fits", {**base, "capacity": 2})
    assert fitted.status_code == 200, fitted.text
    assert inventory(env, GYM)["reserved"] == inventory(env, GYM)["capacity"] == 2
    assert [item["startAt"][11:16] for item in slots(env, "gym")] == ["11:00", "12:00"]
    env.clock.now = datetime.fromisoformat(AT_10)
    error(property_post(env, property_headers, "gym", "rules", "still-active",
                        {**base, "expectedRuleVersion": 2, "enabled": False}), 409, "slot_conflict")
    env.clock.now = datetime.fromisoformat(AT_11)
    disabled = property_post(env, property_headers, "gym", "rules", "ended",
                             {**base, "expectedRuleVersion": 2, "enabled": False})
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["enabled"] is False and disabled.json()["capacity"] == 2
    assert slots(env, "gym") == []
    assert all(record["status"] == "confirmed" for record in all_rows(env, "facility_bookings"))


def test_blackout_database_failure_rolls_back_rule_pointer_blackout_and_outbox(env, property_headers):
    mark_mapped(env, GYM)
    make_booking(env, "existing", offered=offer_id(slots(env, "gym"), GYM))
    watched = ["facility_blackouts", "facilities", "facility_rule_versions", "facility_capacity_slots",
               "facility_slots", "facility_calendar_projections", "facility_calendar_sync_jobs", "operations"]
    previous = {table: all_rows(env, table) for table in watched}
    with env.db.write_transaction() as conn:
        conn.execute("""
            CREATE TRIGGER fail_e1_outbox BEFORE INSERT ON facility_calendar_sync_jobs
            BEGIN SELECT RAISE(ABORT, 'injected outbox failure'); END
        """)
    body = blackout_body(1, GYM, start=AT_11, end=AT_12)
    with pytest.raises(sqlite3.IntegrityError, match="injected outbox failure"):
        property_post(env, property_headers, "gym", "blackouts", "atomic", body)
    assert {table: all_rows(env, table) for table in watched} == previous
    assert offer_id(slots(env, "gym"), GYM, AT_11)
    with env.db.write_transaction() as conn:
        conn.execute("DROP TRIGGER fail_e1_outbox")
    recovered = property_post(env, property_headers, "gym", "blackouts", "atomic", body)
    assert recovered.status_code == 200, recovered.text
    assert current_version(env, "gym") == recovered.json()["ruleVersion"] == inventory(env, GYM)["rule_version"] == 2
    assert inventory(env, GYM)["reserved"] == 1
    assert [item["startAt"][11:16] for item in slots(env, "gym")] == ["10:00", "12:00"]


def test_blackout_lift_updates_previously_blocked_capacity_slot(env, property_headers):
    mark_mapped(env, GYM)
    old = make_booking(env, "generate", offered=offer_id(slots(env, "gym"), GYM))["data"]["bookingId"]
    cancel(env, old, "clear")
    created = property_post(env, property_headers, "gym", "blackouts", "create", blackout_body(1, GYM))
    assert created.status_code == 200, created.text
    update = property_post(env, property_headers, "gym", "rules", "capacity",
                           {"resourceId": GYM, "capacity": 19, "expectedRuleVersion": 2})
    assert update.status_code == 200, update.text
    assert inventory(env, GYM)["rule_version"] == 1
    path = f"blackouts/{created.json()['blackoutId']}/lift"
    lifted = property_post(env, property_headers, "gym", path, "lift",
                           {"expectedVersion": 1, "expectedRuleVersion": 3})
    assert lifted.status_code == 200, lifted.text
    slot = inventory(env, GYM)
    assert (slot["capacity"], slot["reserved"], slot["rule_version"]) == (19, 0, 4)
    assert slots(env, "gym")[0]["remaining"] == 19
    assert booking(env, old)["status"] == "cancelled"


def test_all_six_catalog_entries_and_unmapped_resources_fail_closed(env, property_headers):
    # An operator may explicitly require external-calendar coverage for all courts.
    env.svc.facility_queries.local_schedule = False
    response = env.client.get("/api/facilities", headers=RENTER)
    assert response.status_code == 200
    items = response.json()["items"]
    assert {item["facilityId"]: (item["openingWindows"], item["durationMinutes"]) for item in items} == {
        "basketball": ([{"startLocal": "09:00", "endLocal": "21:00"}], [60]),
        "board_game_room": ([{"startLocal": "00:00", "endLocal": "24:00"}], [60, 120]),
        "gym": ([{"startLocal": "00:00", "endLocal": "24:00"}], [60]),
        "pool": ([{"startLocal": "10:00", "endLocal": "20:00"}], [60]),
        "soccer": ([{"startLocal": "09:00", "endLocal": "21:00"}], [60]),
        "tennis": ([{"startLocal": "10:00", "endLocal": "20:00"}], [60]),
    }
    assert [item["facilityId"] for item in items] == ["basketball", "board_game_room", "gym", "pool", "soccer", "tennis"]
    for item in items:
        ids = [resource["resourceId"] for resource in item["resources"]]
        assert ids == sorted(ids) and item["enabled"] and item["ruleVersion"] == 1
        assert all(resource["enabled"] for resource in item["resources"])
    resources = {resource["resourceId"]: resource for item in items for resource in item["resources"]}
    assert len(resources) == 12
    assert {row["resource_id"]: row["calendar_id"] for row in all_rows(env, "facility_resources")
            if row["calendar_id"] is not None} == {SOCCER: SOCCER_CALENDAR_ID}
    for court in (1, 2):
        full = resources[f"basketball-full-{court}"]
        assert (full["kind"], full["capacity"], full["memberResourceIds"]) == (
            "composite", 0, [f"basketball-{court}-left", f"basketball-{court}-right"],
        )
    assert (resources[GYM]["capacity"], resources[POOL]["capacity"]) == (15, 30)
    assert "calendarId" not in response.text
    items[0]["resources"][0]["calendarId"] = "unexpected"
    with pytest.raises(ValidationError, match="extra_forbidden"):
        FacilityCatalogResponse.model_validate(response.json() | {"items": items})
    with env.db.write_transaction() as conn:
        invalid = [
            "INSERT INTO facility_resources VALUES ('unlisted', 'gym', 'exclusive', 'Test', NULL, 1, 1)",
            "UPDATE facility_resource_members SET composite_id = 'basketball-full-2' WHERE member_id = 'basketball-1-left'",
            "UPDATE facility_resources SET kind = 'exclusive', capacity = 1 WHERE resource_id = 'basketball-full-2'",
        ]
        for statement in invalid:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
    assert env.fake.calls == []
    error(request_slots(env, ["gym", "pool", "basketball"]), 503, "availability_unknown")
    assert env.fake.calls == []
    partial = request_slots(env, ["soccer", "gym"]).json()
    assert partial["queryStatus"] == "partial" and partial["warningCode"] == "availability_unknown"
    assert {item["facilityId"] for item in partial["items"]} == {"soccer"}
    env.settings.zrent_enable_facilities = False
    error(env.client.get("/api/facilities", headers=RENTER), 422, "unsupported_action")
    error(request_slots(env, "tennis"), 422, "unsupported_action")
    error(property_post(env, property_headers, "gym", "blackouts", "disabled", blackout_body(1)),
          422, "unsupported_action")


D4_RESOURCE_TABLE = """
CREATE TABLE IF NOT EXISTS facility_resources (
    resource_id TEXT NOT NULL PRIMARY KEY CHECK (resource_id <> ''),
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    kind TEXT NOT NULL CHECK (kind IN ('exclusive', 'capacity', 'composite')),
    label TEXT NOT NULL,
    calendar_id TEXT,
    capacity INTEGER NOT NULL CHECK (typeof(capacity) = 'integer'),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    CHECK (
        (kind = 'exclusive' AND capacity = 1)
        OR (kind = 'capacity' AND capacity > 0)
        OR (kind = 'composite' AND capacity = 0 AND calendar_id IS NULL)
    ),
    CHECK (enabled = 0 OR kind = 'composite' OR calendar_id IS NOT NULL
           OR (facility_id = 'soccer' AND resource_id = 'soccer-field-1')),
    UNIQUE (facility_id, resource_id)
);
"""

D4_MEMBER_TABLE = """
CREATE TABLE IF NOT EXISTS facility_resource_members (
    facility_id TEXT NOT NULL,
    composite_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    PRIMARY KEY (composite_id, member_id),
    UNIQUE (member_id),
    CHECK (composite_id <> member_id),
    CHECK (
        facility_id = 'basketball' AND member_id IN (
            'basketball-1-left', 'basketball-1-right', 'basketball-2-left', 'basketball-2-right'
        )
    ),
    FOREIGN KEY (facility_id, composite_id) REFERENCES facility_resources(facility_id, resource_id),
    FOREIGN KEY (facility_id, member_id) REFERENCES facility_resources(facility_id, resource_id)
);
"""


def test_upgrade_real_d4_schema_preserves_soccer_parking_review_and_payment(env, tmp_path, monkeypatch):
    legacy_schema = FACILITY_SCHEMA_SQL.replace(RESOURCE_TABLE_SQL, D4_RESOURCE_TABLE).replace(
        MEMBER_TABLE_SQL, D4_MEMBER_TABLE,
    )
    monkeypatch.setattr(env.settings, "zrent_db_path", str(tmp_path / "pre-e1.sqlite"))
    with monkeypatch.context() as legacy_patch:
        legacy_patch.setattr(database, "FACILITY_SCHEMA_SQL", legacy_schema)
        legacy_patch.setattr(database, "seed_remaining_facilities", lambda conn: None)
        app = env.make_app()
    with TestClient(app) as client:
        old = SimpleNamespace(**(vars(env) | {"client": client, "svc": app.state.zrent_service,
                                            "db": app.state.zrent_service.db}))
        mark_mapped(old, SOCCER)
        seed_residence(client, room_id="B02", holder_key=HOLDER_KEY, suffix="a")
        assert [item["facilityId"] for item in client.get("/api/facilities", headers=RENTER).json()["items"]] == ["soccer"]
        booked = make_booking(old, "legacy")
        park = parking(client)
        review = publish(client, draft_review(client))
        reviews_before = client.get(PUBLIC_URL).json()
        with old.db.write_transaction() as conn:
            conn.execute("""
                INSERT INTO payments (
                    payment_id, lease_id, request_id, user_id, room_id, billing_month, idempotency_key,
                    amount_micro_ccd, recipient, status, created_at
                ) VALUES ('seed-payment', 'lease-a', ?, ?, 'B02', '2026-12', 'seed', 1, 'fixture', 'pending', ?)
            """, (park["requestId"], RENTER["X-ZRent-User-Id"], utc_text(NOW)))
        preserved = {table: all_rows(old, table) for table in (
            "requests", "payments", "reviews", "facility_bookings", "facility_exclusive_allocations",
            "facility_booking_user_slots", "facility_calendar_sync_links", "facility_slot_offers",
        )}

    for _ in range(2):
        app = env.make_app()
        with TestClient(app) as client:
            upgraded = SimpleNamespace(client=client, db=app.state.zrent_service.db)
            assert count(upgraded, "facilities") == 6 and count(upgraded, "facility_resource_members") == 4
            assert {table: all_rows(upgraded, table) for table in preserved} == preserved
            assert details(upgraded, booked["data"]["bookingId"]).json()["status"] == "confirmed"
            assert read_request(upgraded, park["requestId"]) == park
            assert read_request(upgraded, review["requestId"]) == review
            assert client.get(PUBLIC_URL).json() == reviews_before
            with upgraded.db.read() as conn:
                assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
                assert not conn.execute("PRAGMA foreign_key_check").fetchall()
