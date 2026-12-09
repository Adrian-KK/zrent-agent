"""Renter self-issuance and demo resets through the local REST API."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.business.facility_capacity import claim_capacity_slot, ensure_facility_slot
from app.db.facility_projection import queue_projection, refresh_request_calendar
from test_payments import (
    OTHER, RENTER, bound_agent, error_code, final_transfer, income_request, payments, report, wait_until,
)


ISSUE = "/api/me/residency/issue"
CLEAR = "/api/me/history/clear"
ROOM = "A01-3B"
RESET_RENTER = {"X-ZRent-User-Id": "reset-renter"}
RENTAL_COUNTS = {
    "leases": 0, "occupancies": 0, "credentialIssues": 0, "payments": 0, "requests": 0,
    "consents": 0, "proofRequests": 0, "reviewDrafts": 0, "reviews": 0, "operations": 0,
}
FACILITY_TABLES = {
    "facility_bookings": "facilityBookings",
    "facility_calendar_sync_links": "facilityCalendarSyncLinks",
    "facility_booking_residence_links": "facilityBookingResidenceLinks",
    "facility_verified_residence_links": "facilityVerifiedResidenceLinks",
    "facility_entry_challenges": "facilityEntryChallenges",
    "facility_entry_events": "facilityEntryEvents",
    "facility_booking_user_slots": "facilityBookingUserSlots",
    "facility_exclusive_allocations": "facilityExclusiveAllocations",
    "facility_capacity_allocations": "facilityCapacityAllocations",
}
EMPTY_COUNTS = RENTAL_COUNTS | dict.fromkeys(FACILITY_TABLES.values(), 0)


def payment_intent(client, renter, room=ROOM):
    request_id = income_request(client, renter=renter, room=room)
    intent = client.post(
        "/api/payments", headers={**renter, "Idempotency-Key": f"pay-{room}"},
        json={"roomId": room, "requestId": request_id},
    )
    assert intent.status_code == 201, intent.text
    return intent.json()


def occupancy_id(payment):
    return "occ-" + payment["leaseId"].removeprefix("lease-")


def test_self_issue_paid_new_room_and_retry(payments):
    client, chain, _ = payments
    payment = payment_intent(client, RENTER)
    path = f"/api/payments/{payment['paymentId']}"
    chain["result"] = {**final_transfer(payment), "amount": str(payment["amountMicroCcd"])}
    assert report(client, path).status_code == 202
    wait_until(client, path, "confirmed")

    expected = {
        "ok": True, "occupancyStatus": "confirmed", "credentialStatus": "pending_issuance",
        "issuanceStage": "awaiting_issuer", "issuerTrackingEnabled": False, "registrationExplorerUrl": None,
        "roomId": ROOM, "roomName": "林荫公寓 · 一居室", "buildingId": "A01", "zoneId": "A",
    }
    first = client.post(ISSUE, headers=RENTER, json={})
    second = client.post(ISSUE, headers=RENTER, json={})
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == expected
    assert client.get("/api/me/residency", headers=RENTER).json() == expected

    occ_id = occupancy_id(payment)
    operation_id = f"self-issue-{occ_id}"
    db = client.app.state.zrent_service.db
    with db.read() as conn:
        issues = conn.execute("""
            SELECT i.issue_id, i.holder_ref, o.version, o.confirmed_at
            FROM credential_issues i JOIN occupancies o USING (occupancy_id)
            WHERE occupancy_id = ?
        """, (occ_id,)).fetchall()
        assert len(issues) == 1
        assert issues[0]["version"] == 2 and issues[0]["confirmed_at"]
        assert issues[0]["holder_ref"] == payment["leaseId"]
        assert issues[0]["issue_id"].startswith("issue_") and len(issues[0]["issue_id"]) == 22
        events = conn.execute("""
            SELECT actor_type, event_type, outcome, metadata_json FROM audit_events WHERE operation_id = ?
        """, (operation_id,)).fetchall()
        assert len(events) == 1
        assert tuple(events[0])[:3] == ("renter", "renter.residency_self_issued", "pending_issuance")
        assert json.loads(events[0]["metadata_json"]) == {"roomId": ROOM, "version": 2}

    with db.write_transaction() as conn:
        assert conn.execute(
            "UPDATE operations SET payload_hash = 'different' WHERE operation_id = ?", (operation_id,),
        ).rowcount == 1
    assert error_code(client.post(ISSUE, headers=RENTER, json={}), 409) == "idempotency_conflict"


def test_self_issue_old_payment_demo_lease_without_occupancy(payments):
    client, _, _ = payments
    svc = client.app.state.zrent_service
    now = datetime.now(timezone.utc).isoformat()
    with svc.db.write_transaction() as conn:
        conn.execute("""
            INSERT INTO leases (lease_id, property_id, user_id, room_id, holder_ref, status, starts_at, ends_at)
            VALUES ('lease-old', ?, ?, 'A01-3A', 'fixture-holder', 'payment_demo', ?, ?)
        """, (svc.catalog.community["id"], OTHER["X-ZRent-User-Id"], now, now))
    assert error_code(client.post(ISSUE, headers=OTHER, json={}), 404) == "not_found_or_not_owned"


def test_self_issue_with_pending_payment(payments):
    client, _, _ = payments
    payment = payment_intent(client, OTHER)
    assert payment["status"] == "pending"
    assert error_code(client.post(ISSUE, headers=OTHER, json={}), 409) == "payment_required"
    assert client.get("/api/me/residency", headers=OTHER).json()["occupancyStatus"] == "not_confirmed"


def test_self_issue_without_any_owned_lease(payments):
    client, _, _ = payments
    assert error_code(client.post(ISSUE, headers=OTHER, json={}), 404) == "not_found_or_not_owned"


@pytest.mark.parametrize("lease_status, starts_in_days, ends_in_days", [
    ("cancelled", -1, 1),
    ("active", -2, -1),
    ("active", 1, 2),
])
def test_self_issue_checks_lease_before_payment(payments, lease_status, starts_in_days, ends_in_days):
    client, _, _ = payments
    payment = payment_intent(client, OTHER)
    now = datetime.now(timezone.utc)
    with client.app.state.zrent_service.db.write_transaction() as conn:
        conn.execute("UPDATE leases SET status = ?, starts_at = ?, ends_at = ? WHERE lease_id = ?", (
            lease_status, (now + timedelta(days=starts_in_days)).isoformat(),
            (now + timedelta(days=ends_in_days)).isoformat(), payment["leaseId"],
        ))
    assert error_code(client.post(ISSUE, headers=OTHER, json={}), 409) == "lease_not_active"


def seed_renter_history(client, renter, room):
    payment = payment_intent(client, renter, room)
    db = client.app.state.zrent_service.db
    now = datetime.now(timezone.utc).isoformat()
    with db.write_transaction() as conn:
        conn.execute("UPDATE payments SET status = 'confirmed', confirmed_at = ? WHERE payment_id = ?",
                     (now, payment["paymentId"]))
    assert client.post(ISSUE, headers=renter, json={}).status_code == 200

    occ_id = occupancy_id(payment)
    request_id = payment["requestId"]
    user_id = renter["X-ZRent-User-Id"]
    draft_id = f"draft-{user_id}"
    tx = f"fixture-transaction-{user_id}"
    with db.write_transaction() as conn:
        issue_id = conn.execute("SELECT issue_id FROM credential_issues WHERE occupancy_id = ?",
                                (occ_id,)).fetchone()["issue_id"]
        conn.execute("""
            INSERT INTO credential_issue_receipts
                (issue_id, transaction_hash, registry_index, registry_subindex, valid_until, recorded_at)
            VALUES (?, ?, 1, 0, ?, ?)
        """, (issue_id, tx, now, now))
        conn.execute("""
            INSERT INTO credential_issuance_submissions
                (issue_id, transaction_hash, building_id, holder_key_hash, registry_index, registry_subindex,
                 status, created_at)
            VALUES (?, ?, 'A01', 'fixture-holder', 1, 0, 'issued', ?)
        """, (issue_id, tx, now))
        conn.execute("""
            INSERT INTO credential_issuance_dispatches (issue_id, operation_id, expires_at) VALUES (?, ?, ?)
        """, (issue_id, f"dispatch-{user_id}", now))
        conn.execute("""
            INSERT INTO credential_issuance_replacements
                (replacement_id, issue_id, operation_id, holder_key_hash, commitment_digest,
                 status, created_at, updated_at)
            VALUES (?, ?, ?, 'fixture-holder', 'fixture-digest', 'rejected', ?, ?)
        """, (f"replacement-{user_id}", issue_id, f"replace-{user_id}", now, now))
        conn.execute("""
            INSERT INTO review_drafts (draft_id, user_id, community_id, body, tags_json, version, request_id)
            VALUES (?, ?, 'zrent-harbor', 'fixture review', '[]', 1, ?)
        """, (draft_id, user_id, request_id))
        conn.execute("""
            INSERT INTO reviews (request_id, draft_id, draft_version, community_id, body, tags_json,
                                 verified_at, valid_until)
            VALUES (?, ?, 1, 'zrent-harbor', 'fixture review', '[]', ?, ?)
        """, (request_id, draft_id, now, now))
        conn.executemany("""
            INSERT INTO operations (principal, action, operation_id, payload_hash,
                                    resource_kind, resource_id, status, created_at)
            VALUES (?, 'fixture', ?, 'fixture-hash', ?, ?, 'committed', ?)
        """, [(f"renter:{user_id}", f"fixture-{kind}-{user_id}", kind, payment[key], now)
              for kind, key in (("lease", "leaseId"), ("payment", "paymentId"))])
    return payment, issue_id


def test_clear_deletes_only_owned_data_and_keeps_audit_and_conversations(payments):
    client, _, _ = payments
    a_payment, a_issue = seed_renter_history(client, RESET_RENTER, ROOM)
    b_payment, b_issue = seed_renter_history(client, OTHER, "C02-6A")
    conversation = client.post("/api/conversations", headers=RESET_RENTER, json={}).json()["conversationId"]
    db = client.app.state.zrent_service.db
    now = datetime.now(timezone.utc).isoformat()
    with db.write_transaction() as conn:
        conn.execute("""
            INSERT INTO conversation_runs
                (run_id, conversation_id, user_id, client_message_id, text_hash, status, created_at, updated_at)
            VALUES ('reset-run', ?, ?, 'fixture-message', 'fixture-hash', 'completed', ?, ?)
        """, (conversation, RESET_RENTER["X-ZRent-User-Id"], now, now))
        audit_before = conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]

    response = client.post(CLEAR, headers=RESET_RENTER, json={})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "cleared": True, "deleted": EMPTY_COUNTS | dict.fromkeys(RENTAL_COUNTS, 1) | {"operations": 5},
    }
    with db.read() as conn:
        owned_rows = [
            ("leases", "lease_id", a_payment["leaseId"], b_payment["leaseId"]),
            ("occupancies", "occupancy_id", occupancy_id(a_payment), occupancy_id(b_payment)),
            ("payments", "payment_id", a_payment["paymentId"], b_payment["paymentId"]),
            *((table, "issue_id", a_issue, b_issue) for table in (
                "credential_issues", "credential_issue_receipts", "credential_issuance_submissions",
                "credential_issuance_dispatches", "credential_issuance_replacements",
            )),
            *((table, "request_id", a_payment["requestId"], b_payment["requestId"]) for table in (
                "requests", "consents", "proof_requests", "review_drafts", "reviews",
            )),
        ]
        for table, key, a_id, b_id in owned_rows:
            rows = conn.execute(f"SELECT {key} FROM {table} WHERE {key} IN (?, ?)", (a_id, b_id)).fetchall()
            assert [row[0] for row in rows] == [b_id], table
        for renter, count in ((RESET_RENTER, 0), (OTHER, 5)):
            principal = f"renter:{renter['X-ZRent-User-Id']}"
            assert conn.execute("SELECT COUNT(*) FROM operations WHERE principal = ?",
                                (principal,)).fetchone()[0] == count
        assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == audit_before
        assert conn.execute("SELECT 1 FROM conversations WHERE conversation_id = ?", (conversation,)).fetchone()
        assert conn.execute("SELECT 1 FROM conversation_runs WHERE run_id = 'reset-run'").fetchone()
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_clear_then_rerent_same_room_with_same_idempotency_keys(payments):
    client, _, _ = payments
    old, _ = seed_renter_history(client, RESET_RENTER, ROOM)
    blocked = client.post(
        "/api/payments", headers={**RESET_RENTER, "Idempotency-Key": "different-payment-key"},
        json={"roomId": ROOM, "requestId": old["requestId"]},
    )
    assert error_code(blocked, 409) == "payment_already_exists"
    assert client.post(CLEAR, headers=RESET_RENTER, json={}).status_code == 200
    new = payment_intent(client, RESET_RENTER)
    assert new["status"] == "pending"
    for key in ("requestId", "paymentId", "leaseId"):
        assert new[key] != old[key]
    with client.app.state.zrent_service.db.read() as conn:
        rows = conn.execute("""
            SELECT lease_id, occupancy_id, version, confirmed_at FROM leases JOIN occupancies USING (lease_id)
            WHERE user_id = ? AND room_id = ?
        """, (RESET_RENTER["X-ZRent-User-Id"], ROOM)).fetchall()
        assert [tuple(row) for row in rows] == [(new["leaseId"], occupancy_id(new), 1, None)]


def seed_facility_history(client, renter, payment, issue_id, *, facility="soccer"):
    user_id = renter["X-ZRent-User-Id"]
    request_id, booking_id = f"facility-request-{user_id}", f"booking-{user_id}"
    occ_id = occupancy_id(payment)
    terminal_id, parent_id, challenge_id = f"terminal-{facility}", f"terminal-use-{user_id}", f"entry-{user_id}"
    start = "2026-12-04T15:00:00.000Z"
    end = "2026-12-04T16:00:00.000Z"
    expires = "2026-12-04T15:01:00.000Z"
    db = client.app.state.zrent_service.db
    with db.write_transaction() as conn:
        resource = conn.execute("SELECT * FROM facility_resources WHERE facility_id = ?", (facility,)).fetchone()
        resource_id = resource["resource_id"]
        conn.execute("""
            INSERT INTO requests (request_id, user_id, agent_profile_id, action, target_json, policy_snapshot_json,
                                  version, proof_status, business_status, wait_reason, next_action,
                                  expires_at, created_at, updated_at)
            SELECT ?, user_id, agent_profile_id, 'facility_booking', '{}', '{}', version, proof_status,
                   'confirmed', wait_reason, next_action, expires_at, created_at, updated_at
            FROM requests WHERE request_id = ?
        """, (request_id, payment["requestId"]))
        conn.execute("""
            INSERT INTO facility_bookings (booking_id, request_id, user_id, facility_id, selected_resource_id,
                atomic_resource_ids_json, start_utc, end_utc, timezone, status, quantity, version, rule_version,
                created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'America/New_York', 'confirmed', 1, 1, 1, ?, ?)
        """, (booking_id, request_id, user_id, facility, resource_id, json.dumps([resource_id]), start, end,
              start, start))
        conn.execute("INSERT INTO facility_booking_user_slots VALUES (?, ?, ?, ?)",
                     (user_id, facility, start, booking_id))
        conn.execute("INSERT INTO facility_booking_residence_links VALUES (?, ?, ?, ?)",
                     (booking_id, issue_id, occ_id, start))
        conn.execute("""
            INSERT INTO facility_verified_residence_links
                (issue_id, occupancy_id, user_id, occupancy_version, validated_at) VALUES (?, ?, ?, 2, ?)
        """, (issue_id, occ_id, user_id, start))
        if resource["kind"] == "capacity":
            claim_capacity_slot(conn, resource_id=resource_id, slot_start_utc=start, booking_id=booking_id,
                                capacity=resource["capacity"], current_rule_version=1, frozen_rule_version=1)
        else:
            ensure_facility_slot(conn, resource_id, start)
            conn.execute("INSERT INTO facility_exclusive_allocations VALUES (?, ?, ?)",
                         (resource_id, start, booking_id))
        queue_projection(conn, resource_id, start, start, request_id=request_id, bookings=((booking_id, 1),))
        refresh_request_calendar(conn, request_id, start)

        conn.execute("INSERT INTO facility_passkey_accounts VALUES (?, 'test.invalid', randomblob(32))", (user_id,))
        conn.execute("INSERT OR IGNORE INTO facility_access_terminals VALUES (?, ?, 1, 1)", (terminal_id, facility))
        conn.execute("""
            INSERT INTO facility_terminal_challenges (terminal_challenge_id, terminal_id, facility_id,
                term_version, nonce_digest, nonce_key_version, created_at, expires_at, consumed_at)
            VALUES (?, ?, ?, 1, ?, 'fixture', ?, ?, ?)
        """, (parent_id, terminal_id, facility, parent_id, start, expires, start))
        conn.execute("""
            INSERT INTO facility_entry_challenges (entry_challenge_id, terminal_challenge_id, booking_id,
                booking_version, user_id, rp_id, origin, passkey_ids_json, issue_id, occupancy_id,
                occupancy_version, challenge_digest, challenge_key_version, created_at, expires_at, consumed_at)
            VALUES (?, ?, ?, 1, ?, 'test.invalid', 'https://test.invalid', '[]', ?, ?, 2, ?, 'fixture', ?, ?, ?)
        """, (challenge_id, parent_id, booking_id, user_id, issue_id, occ_id, challenge_id, start, expires, start))
        conn.execute("""
            INSERT INTO facility_entry_events (entry_event_id, terminal_challenge_id, entry_challenge_id,
                booking_id, booking_version, facility_id, start_utc, end_utc, decided_at, outcome)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, 'allowed')
        """, (f"event-{user_id}", parent_id, challenge_id, booking_id, facility, start, end, start))


def test_clear_deletes_facility_booking_and_its_residency_history(payments):
    client, _, _ = payments
    payment, issue_id = seed_renter_history(client, RESET_RENTER, ROOM)
    seed_facility_history(client, RESET_RENTER, payment, issue_id)

    response = client.post(CLEAR, headers=RESET_RENTER, json={})
    assert response.status_code == 200, response.text
    assert response.json() == {"cleared": True, "deleted": (
        dict.fromkeys(EMPTY_COUNTS, 1) | {"operations": 5, "requests": 2, "facilityCapacityAllocations": 0}
    )}
    db = client.app.state.zrent_service.db
    with db.read() as conn:
        for table in (*FACILITY_TABLES, "payments", "requests", "credential_issues", "credential_issue_receipts"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
        assert conn.execute("SELECT 1 FROM leases WHERE lease_id = ?", (payment["leaseId"],)).fetchone() is None
        assert conn.execute("SELECT 1 FROM occupancies WHERE occupancy_id = ?",
                            (occupancy_id(payment),)).fetchone() is None
        assert conn.execute("SELECT COUNT(*) FROM facility_access_terminals").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM facility_passkey_accounts").fetchone()[0] == 1
        assert conn.execute("SELECT desired_version FROM facility_calendar_projections").fetchone()[0] == 2
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_clear_preserves_other_renters_facility_history_and_shared_capacity(payments):
    client, _, _ = payments
    db = client.app.state.zrent_service.db
    b_payment, b_issue = seed_renter_history(client, OTHER, "C02-6A")
    seed_facility_history(client, OTHER, b_payment, b_issue, facility="gym")
    tables = (
        *FACILITY_TABLES, "facility_capacity_slots", "leases", "occupancies", "payments", "requests", "consents",
        "proof_requests", "review_drafts", "reviews", "operations", "credential_issues", "credential_issue_receipts",
        "credential_issuance_submissions", "credential_issuance_dispatches", "credential_issuance_replacements",
    )
    with db.read() as conn:
        before = {table: {tuple(row) for row in conn.execute(f"SELECT * FROM {table}")} for table in tables}

    a_payment, a_issue = seed_renter_history(client, RESET_RENTER, ROOM)
    seed_facility_history(client, RESET_RENTER, a_payment, a_issue, facility="gym")
    with db.read() as conn:
        assert conn.execute("SELECT reserved FROM facility_capacity_slots").fetchone()[0] == 2

    response = client.post(CLEAR, headers=RESET_RENTER, json={})
    assert response.status_code == 200, response.text
    assert response.json()["deleted"]["facilityCapacityAllocations"] == 1
    with db.read() as conn:
        for table in tables:
            assert {tuple(row) for row in conn.execute(f"SELECT * FROM {table}")} == before[table], table
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_clear_empty_history(payments):
    client, _, _ = payments
    response = client.post(CLEAR, headers=OTHER, json={})
    assert response.status_code == 200
    assert response.json() == {"cleared": True, "deleted": EMPTY_COUNTS}


@pytest.mark.parametrize("path", [ISSUE, CLEAR])
def test_renter_actions_require_renter_identity(payments, path):
    client, _, _ = payments
    assert error_code(client.post(path, json={}), 401) == "unauthenticated"
    assert error_code(client.post(path, headers=bound_agent(client), json={}), 401) == "unauthenticated"
