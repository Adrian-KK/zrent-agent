"""Integration coverage for testnet rent payments and the occupancy gate."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Event
import time
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from test_s1_backend import FakeVerifier
from app.config import Settings
from app.db.seed_demo_residency import (
    B02_DEMO_LEASE_ID,
    B02_DEMO_OCCUPANCY_ID,
    B02_DEMO_USER_ID,
    seed_b02_demo_lease,
)
from app.main import create_app
from app.trust.badge import AgentBadgeGate
import app.payments.service as payment_service


RENTER = {"X-ZRent-User-Id": B02_DEMO_USER_ID}
OTHER = {"X-ZRent-User-Id": "another-renter"}
PROPERTY = {"X-ZRent-Property-Token": "payment-property-demo", "Idempotency-Key": "confirm-occupancy"}
RECIPIENT = "3bybdfgUt9QXP35kotmTnhb7wzQA255SepqqzUm4qmCFo1iGpK"
PAYER = "3bVnEBZy27w7d35kVLVzSL7AumNAeyePjUdCfQrnoUTbunKEx5"
TX = "ab" * 32
STATUS_URL = "https://wallet-proxy.testnet.concordium.com/v0/submissionStatus/"


def make_app(tmp_path, *, enabled=True, network="testnet"):
    settings = Settings(
        zrent_db_path=str(tmp_path / "payments.db"),
        zrent_enable_payments=enabled,
        zrent_concordium_network=network,
        zrent_payment_recipient=RECIPIENT,
        zrent_income_registry_index=13117,
        zrent_agent_badge_mode="active",
        zrent_service_token="payment-agent-demo",
        zrent_property_service_token=SecretStr(PROPERTY["X-ZRent-Property-Token"]),
        zrent_issuer_service_token=None,
        zrent_opencode_url=None,
    )
    app = create_app(settings=settings, verifier=FakeVerifier(), badge_gate=AgentBadgeGate())
    svc = app.state.zrent_service
    seed_b02_demo_lease(svc.db, svc.catalog.community["id"])
    return app


def income_request(client, *, verified=True, renter=RENTER, room="B02", attempt="1"):
    draft = client.post(
        "/api/requests", headers={**renter, "Idempotency-Key": f"income-{room}-{attempt}"},
        json={"action": "income_precheck", "target": {"roomId": room}},
    )
    assert draft.status_code in (200, 201)
    request_id = draft.json()["requestId"]
    if not verified:
        return request_id
    path = f"/api/requests/{request_id}"
    consent = client.post(
        path + "/consent", headers={**renter, "Idempotency-Key": f"consent-{request_id}"},
        json={"expectedVersion": 1},
    )
    assert consent.status_code == 200
    proof = client.get(path + "/proof-request", headers=renter).json()
    result = client.post(
        path + "/presentation", headers=renter, json={
            "outcome": "presentation",
            "presentation": {"presentationContext": proof["challenge"], "requestedStatement": [proof["statement"]]},
        },
    )
    assert result.status_code == 200
    assert (result.json()["proofStatus"], result.json()["businessStatus"]) == ("verified", "completed")
    return request_id


@pytest.fixture
def payments(tmp_path, monkeypatch):
    observed = Event()
    chain = {"result": {"status": "absent"}}

    async def lookup(_client, url):
        assert url == STATUS_URL + TX
        observed.set()
        result = chain["result"]
        if isinstance(result, httpx.HTTPError):
            raise result
        return httpx.Response(200, json=result, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", lookup)
    monkeypatch.setattr(payment_service, "POLL_INTERVAL", 0.02)
    with TestClient(make_app(tmp_path)) as client:
        yield client, chain, observed


def create(client, request_id, *, key="pay-b02", headers=RENTER, **fields):
    return client.post(
        "/api/payments", headers={**headers, "Idempotency-Key": key},
        json={"roomId": "B02", "leaseId": B02_DEMO_LEASE_ID, "requestId": request_id, **fields},
    )


def report(client, path, *, headers=RENTER, **fields):
    return client.post(
        path + "/transaction", headers=headers, json={"transactionHash": TX, "payerAddress": PAYER, **fields}
    )


def confirm_move_in(client):
    return client.post(
        f"/api/property/occupancies/{B02_DEMO_OCCUPANCY_ID}/confirm",
        headers=PROPERTY, json={"expectedVersion": 1},
    )


def final_transfer(payment):
    return {
        "status": "finalized", "outcome": "success", "transactionHash": TX, "sender": PAYER,
        "to": RECIPIENT, "amount": "6900000", "memo": "7846" + payment["memo"].encode().hex(),
    }


def wait_until(client, path, status):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        response = client.get(path, headers=RENTER)
        assert response.status_code == 200
        payment = response.json()
        if payment["status"] == status:
            return payment
        time.sleep(0.02)
    pytest.fail(f"Payment stayed {payment['status']} instead of reaching {status}")


def error_code(response, status):
    assert response.status_code == status
    return response.json()["error"]["code"]


def test_creation_uses_server_quote_and_requires_verified_income(payments):
    client, _, _ = payments
    draft_id = income_request(client, verified=False)
    assert error_code(create(client, draft_id), 409) == "income_precheck_required"
    other_room = income_request(client, room="C03")
    assert error_code(create(client, other_room), 422) == "payment_target_mismatch"
    request_id = income_request(client)
    assert error_code(create(client, request_id, amountCcd="6.8"), 409) == "payment_quote_mismatch"
    assert error_code(create(client, request_id, recipient=PAYER), 409) == "payment_quote_mismatch"
    assert error_code(create(client, request_id, status="confirmed"), 422) == "invalid_input"
    missing_key = client.post("/api/payments", headers=RENTER, json={
        "roomId": "B02", "leaseId": B02_DEMO_LEASE_ID, "requestId": request_id,
    })
    assert error_code(missing_key, 422) == "invalid_input"
    response = create(client, request_id, amountCcd="6.900", recipient=RECIPIENT)
    assert response.status_code == 201
    payment = response.json()
    assert (payment["roomId"], payment["leaseId"], payment["requestId"]) == ("B02", B02_DEMO_LEASE_ID, request_id)
    assert (payment["amountCcd"], payment["amountMicroCcd"], payment["recipient"]) == ("6.9", 6_900_000, RECIPIENT)
    assert payment["billingMonth"] == datetime.fromisoformat(payment["createdAt"]).astimezone(timezone.utc).strftime("%Y-%m")
    assert (payment["status"], payment["network"], payment["simulation"]) == ("pending", "testnet", True)
    assert payment["transactionHash"] is None and payment["confirmedAt"] is None


def test_c02_6a_precheck_creates_an_active_lease_and_payment_intent(payments):
    client, _, _ = payments
    room_id = "C02-6A"
    draft_id = income_request(client, room=room_id, verified=False)
    headers = {**RENTER, "Idempotency-Key": "pay-c02-6a"}
    body = {"roomId": room_id, "requestId": draft_id}
    assert error_code(client.post("/api/payments", headers=headers, json=body), 409) == "income_precheck_required"
    request_id = income_request(client, room=room_id)
    request = client.get(f"/api/requests/{request_id}", headers=RENTER).json()
    assert request["data"]["roomId"] == room_id and request["proofStatus"] == "verified"
    body["requestId"] = request_id
    other = client.post("/api/payments", headers={**headers, **OTHER}, json=body)
    assert error_code(other, 404) == "not_found_or_not_owned"
    wrong_room = client.post("/api/payments", headers=headers, json={**body, "roomId": "C03"})
    assert error_code(wrong_room, 422) == "payment_target_mismatch"
    wrong_quote = client.post("/api/payments", headers=headers, json={**body, "amountCcd": "1"})
    assert error_code(wrong_quote, 409) == "payment_quote_mismatch"

    db = client.app.state.zrent_service.db
    with db.read() as conn:
        assert conn.execute("SELECT 1 FROM leases WHERE room_id = ?", (room_id,)).fetchone() is None

    with ThreadPoolExecutor(max_workers=2) as pool:
        intents = [pool.submit(client.post, "/api/payments", headers=headers, json=body) for _ in range(2)]
    results = [intent.result() for intent in intents]
    assert sorted(result.status_code for result in results) == [200, 201]
    payment = results[0].json()
    assert payment == results[1].json()
    lease_id = payment["leaseId"]
    params = {"leaseId": lease_id}
    response = client.get("/api/payments", params=params, headers=RENTER)
    assert response.status_code == 200
    assert response.json() == {"items": [payment]}
    assert (payment["roomId"], payment["leaseId"], payment["requestId"]) == (room_id, lease_id, request_id)
    assert (payment["amountCcd"], payment["amountMicroCcd"], payment["recipient"]) == ("7.22", 7_220_000, RECIPIENT)
    assert payment["simulation"] and payment["status"] == "pending" and payment["transactionHash"] is None
    assert error_code(client.get("/api/payments", params=params, headers=OTHER), 404) == "not_found_or_not_owned"
    explicit_retry = client.post("/api/payments", headers=headers, json={**body, "leaseId": lease_id})
    assert (explicit_retry.status_code, explicit_retry.json()) == (200, payment)

    new_request_id = income_request(client, room=room_id, attempt="2")
    duplicate = client.post(
        "/api/payments", headers={**headers, "Idempotency-Key": "pay-c02-6a-again"},
        json={**body, "requestId": new_request_id},
    )
    assert error_code(duplicate, 409) == "payment_already_exists"
    with db.read() as conn:
        leases = conn.execute("SELECT * FROM leases WHERE room_id = ?", (room_id,)).fetchall()
        lease, = leases
        prefix = "lease-payment-demo-"
        assert lease_id.startswith(prefix)
        assert UUID(hex=lease_id.removeprefix(prefix)).version == 4
        assert (lease["lease_id"], lease["holder_ref"], lease["status"]) == (lease_id, lease_id, "active")
        assert (lease["property_id"], lease["user_id"]) == ("zrent-harbor", B02_DEMO_USER_ID)
        starts_at = datetime.fromisoformat(lease["starts_at"])
        assert starts_at == datetime.fromisoformat(payment["createdAt"])
        assert starts_at.utcoffset() == timedelta(0)
        assert datetime.fromisoformat(lease["ends_at"]) - starts_at == timedelta(days=365)
        occupancy = conn.execute(
            "SELECT occupancy_id, lease_id, version, confirmed_at FROM occupancies WHERE lease_id = ?", (lease_id,),
        ).fetchone()
        assert tuple(occupancy) == ("occ-" + lease_id.removeprefix("lease-"), lease_id, 1, None)


def test_precheck_without_lease_id_uses_existing_property_lease(payments):
    client, _, _ = payments
    request_id = income_request(client)
    body = {"roomId": "B02", "requestId": request_id}
    headers = {**RENTER, "Idempotency-Key": "pay-existing-lease"}
    response = client.post("/api/payments", headers=headers, json=body)
    assert response.status_code == 201
    assert response.json()["leaseId"] == B02_DEMO_LEASE_ID


def test_precheck_without_lease_id_leaves_old_demo_lease_as_is(payments):
    client, _, _ = payments
    room_id = "C02-6A"
    lease_id = "lease-payment-demo-legacy"
    db = client.app.state.zrent_service.db
    with db.write_transaction() as conn:
        legacy = conn.execute("""
            INSERT INTO leases (lease_id, property_id, user_id, room_id, holder_ref, status, starts_at, ends_at)
            SELECT ?, property_id, user_id, ?, ?, 'payment_demo', starts_at, starts_at
            FROM leases WHERE lease_id = ? RETURNING *
        """, (lease_id, room_id, lease_id, B02_DEMO_LEASE_ID)).fetchone()

    request_id = income_request(client, room=room_id)
    response = client.post(
        "/api/payments", headers={**RENTER, "Idempotency-Key": "pay-legacy-lease"},
        json={"roomId": room_id, "requestId": request_id},
    )
    assert response.status_code == 201
    assert response.json()["leaseId"] == lease_id
    with db.read() as conn:
        leases = conn.execute("SELECT * FROM leases WHERE room_id = ?", (room_id,)).fetchall()
        assert [dict(lease) for lease in leases] == [dict(legacy)]
        assert conn.execute("SELECT 1 FROM occupancies WHERE lease_id = ?", (lease_id,)).fetchone() is None


def test_precheck_without_lease_id_cannot_bypass_an_inactive_property_lease(payments):
    client, _, _ = payments
    request_id = income_request(client)
    with client.app.state.zrent_service.db.write_transaction() as conn:
        conn.execute("UPDATE leases SET status = 'inactive' WHERE lease_id = ?", (B02_DEMO_LEASE_ID,))
    response = client.post(
        "/api/payments", headers={**RENTER, "Idempotency-Key": "pay-inactive-lease"},
        json={"roomId": "B02", "requestId": request_id},
    )
    assert error_code(response, 409) == "lease_not_active"


def test_precheck_requires_lease_id_when_multiple_property_leases_are_active(payments):
    client, _, _ = payments
    request_id = income_request(client)
    with client.app.state.zrent_service.db.write_transaction() as conn:
        conn.execute("""
            INSERT INTO leases (lease_id, property_id, user_id, room_id, holder_ref, status, starts_at, ends_at)
            SELECT 'lease-other-b02', property_id, user_id, room_id, holder_ref, status, starts_at, ends_at
            FROM leases WHERE lease_id = ?
        """, (B02_DEMO_LEASE_ID,))
    response = client.post(
        "/api/payments", headers={**RENTER, "Idempotency-Key": "pay-ambiguous-lease"},
        json={"roomId": "B02", "requestId": request_id},
    )
    assert error_code(response, 409) == "lease_id_required"
    assert create(client, request_id).status_code == 201


def test_payment_reads_and_writes_are_scoped_to_owner(payments):
    client, _, _ = payments
    request_id = income_request(client)
    private_request = income_request(client, renter=OTHER)
    assert error_code(create(client, private_request), 404) == "not_found_or_not_owned"
    assert error_code(create(client, request_id, headers=OTHER), 404) == "not_found_or_not_owned"
    payment = create(client, request_id).json()
    path = "/api/payments/" + payment["paymentId"]
    assert error_code(client.get(path), 401) == "unauthenticated"
    assert error_code(client.get(path, headers=OTHER), 404) == "not_found_or_not_owned"
    assert error_code(report(client, path, headers=OTHER), 404) == "not_found_or_not_owned"
    assert error_code(client.post(path + "/cancel", headers=OTHER), 404) == "not_found_or_not_owned"
    params = {"leaseId": B02_DEMO_LEASE_ID}
    assert error_code(client.get("/api/payments", params=params, headers=OTHER), 404) == "not_found_or_not_owned"
    assert client.get("/api/payments", params=params, headers=RENTER).json() == {"items": [payment]}


def test_idempotency_and_concurrent_same_month_duplicate_guard(payments):
    client, _, _ = payments
    request_id = income_request(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(create, client, request_id) for _ in range(2)]
    results = [result.result() for result in requests]
    assert sorted(result.status_code for result in results) == [200, 201]
    assert results[0].json() == results[1].json()
    assert error_code(create(client, request_id, amountCcd="7"), 409) == "idempotency_conflict"
    assert error_code(create(client, request_id, key="different-key"), 409) == "payment_already_exists"


def test_concurrent_different_keys_cannot_open_two_intents(payments):
    client, _, _ = payments
    request_id = income_request(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(create, client, request_id, key=key) for key in ("first", "second")]
    results = [result.result() for result in requests]
    assert sorted(result.status_code for result in results) == [201, 409]
    assert next(result for result in results if result.status_code == 409).json()["error"]["code"] == "payment_already_exists"


def test_final_confirmation_releases_move_in_gate_and_audits_once(payments):
    client, chain, observed = payments
    request_id = income_request(client)
    assert error_code(confirm_move_in(client), 409) == "payment_required"
    payment = create(client, request_id).json()
    path = "/api/payments/" + payment["paymentId"]
    assert error_code(report(client, path, outcome="confirmed"), 422) == "invalid_input"
    chain["result"] = httpx.ReadTimeout("simulated outage")
    reported = report(client, path, transactionHash=TX.upper())
    assert reported.status_code == 202 and reported.json()["transactionHash"] == TX
    assert observed.wait(3)
    assert error_code(report(client, path, transactionHash="cd" * 32), 409) == "payment_conflict"
    assert error_code(client.post(path + "/cancel", headers=RENTER), 409) == "payment_conflict"
    assert client.get(path, headers=RENTER).json()["status"] == "pending"
    chain["result"] = {**final_transfer(payment), "status": "committed"}
    observed.clear()
    assert observed.wait(3)
    assert error_code(confirm_move_in(client), 409) == "payment_required"
    chain["result"] = final_transfer(payment)
    receipt = wait_until(client, path, "confirmed")
    assert receipt["amountCcd"] == "6.9" and receipt["transactionHash"] == TX and receipt["confirmedAt"]
    assert receipt["explorerUrl"] == f"https://ccdexplorer.io/testnet/transaction/{TX}"
    assert "payerAddress" not in receipt and receipt["failureCode"] is None
    assert report(client, path).status_code == 200
    assert create(client, request_id).json() == receipt
    assert error_code(create(client, request_id, key="second-payment"), 409) == "payment_already_exists"
    occupancy = confirm_move_in(client)
    assert occupancy.status_code == 200
    assert (occupancy.json()["occupancyStatus"], occupancy.json()["credentialStatus"]) == ("confirmed", "pending_issuance")
    assert confirm_move_in(client).json() == occupancy.json()

    with client.app.state.zrent_service.db.read() as conn:
        events = conn.execute(
            """SELECT event_type, outcome, actor_type, operation_id, metadata_json
               FROM audit_events WHERE request_id = ? AND event_type LIKE 'payment.%' ORDER BY rowid""",
            (request_id,),
        ).fetchall()
    assert [(row["event_type"], row["outcome"], row["actor_type"]) for row in events] == [
        ("payment.created", "pending", "renter"),
        ("payment.transaction_reported", "pending", "renter"),
        ("payment.confirmed", "confirmed", "system"),
    ]
    assert all(row["operation_id"] == payment["paymentId"] for row in events)
    assert all(json.loads(row["metadata_json"]) == {"roomId": "B02"} for row in events)


def test_new_room_payment_to_pending_residence_issuance(payments):
    client, chain, _ = payments
    room_id = "A01-3B"
    progress_path = "/api/me/payment-progress"
    with client.app.state.zrent_service.db.read() as conn:
        assert conn.execute("SELECT 1 FROM leases WHERE room_id = ?", (room_id,)).fetchone() is None

    request_id = income_request(client, room=room_id)
    intent = client.post(
        "/api/payments", headers={**RENTER, "Idempotency-Key": "pay-new-room"},
        json={"roomId": room_id, "requestId": request_id},
    )
    assert intent.status_code == 201
    payment = intent.json()
    assert payment["status"] == "pending"
    assert client.get(progress_path, headers=RENTER).json() == {"paymentsEnabled": True, "paymentConfirmed": False}
    lease_id = payment["leaseId"]
    occupancy_id = "occ-" + lease_id.removeprefix("lease-")
    lookup_path = "/api/property/occupancies"
    lookup_params = {"lease_id": lease_id}
    confirm_path = f"{lookup_path}/{occupancy_id}/confirm"
    confirm_body = {"expectedVersion": 1}
    initial = client.get(lookup_path, params=lookup_params, headers=PROPERTY)
    assert initial.status_code == 200
    assert initial.json() == {"occupancyId": occupancy_id, "leaseId": lease_id, "version": 1, "confirmedAt": None}
    assert error_code(client.post(confirm_path, headers=PROPERTY, json=confirm_body), 409) == "payment_required"

    payment_path = f"/api/payments/{payment['paymentId']}"
    chain["result"] = {**final_transfer(payment), "amount": str(payment["amountMicroCcd"])}
    assert report(client, payment_path).status_code == 202
    assert wait_until(client, payment_path, "confirmed")["confirmedAt"]

    # The journey must show the verified payment even before the tenant confirms move-in.
    progress = client.get(progress_path, headers=RENTER)
    assert progress.json() == {"paymentsEnabled": True, "paymentConfirmed": True}
    assert "no-store" in progress.headers["Cache-Control"]
    assert client.get(progress_path, headers=OTHER).json()["paymentConfirmed"] is False
    assert client.get(progress_path, headers=bound_agent(client)).status_code == 403
    lookup = client.get(lookup_path, params=lookup_params, headers=PROPERTY)
    assert lookup.status_code == 200 and lookup.json() == initial.json()
    confirm = client.post(confirm_path, headers=PROPERTY, json=confirm_body)
    assert confirm.status_code == 200
    confirmation = confirm.json()
    assert confirmation["version"] == 2 and confirmation["confirmedAt"]
    assert confirmation["credentialIssueId"]
    updated = client.get(lookup_path, params=lookup_params, headers=PROPERTY)
    assert updated.status_code == 200
    assert updated.json() == {**initial.json(), "version": 2, "confirmedAt": confirmation["confirmedAt"]}

    residency = client.get("/api/me/residency", headers=RENTER)
    assert residency.status_code == 200
    assert residency.json() == {
        "ok": True, "occupancyStatus": "confirmed", "credentialStatus": "pending_issuance",
        "issuanceStage": "awaiting_issuer", "issuerTrackingEnabled": False, "registrationExplorerUrl": None,
        "roomId": room_id, "roomName": "林荫公寓 · 一居室", "buildingId": "A01", "zoneId": "A",
    }


@pytest.mark.parametrize("fields,code", [
    ({"outcome": "reject", "rejectReason": "untrusted details"}, "transaction_rejected"),
    ({"amount": "6900001"}, "transaction_mismatch"),
    ({"to": PAYER}, "transaction_mismatch"),
    ({"sender": RECIPIENT}, "transaction_mismatch"),
    ({"memo": None}, "transaction_mismatch"),
    ({"memo": "6162"}, "transaction_mismatch"),
])
def test_failed_transfer_never_creates_receipt_or_unlocks_move_in(payments, fields, code):
    client, chain, _ = payments
    request_id = income_request(client)
    payment = create(client, request_id).json()
    path = "/api/payments/" + payment["paymentId"]
    assert report(client, path).status_code == 202
    chain["result"] = {**final_transfer(payment), **fields}
    failure = wait_until(client, path, "failed")
    assert failure["failureCode"] == code and failure["confirmedAt"] is None
    assert error_code(confirm_move_in(client), 409) == "payment_required"
    assert create(client, request_id, key="retry-after-failure").status_code == 201


def test_wallet_refusal_cancels_only_payment_and_allows_fresh_intent(payments):
    client, _, observed = payments
    request_id = income_request(client)
    payment = create(client, request_id).json()
    path = "/api/payments/" + payment["paymentId"]
    before = client.get(f"/api/requests/{request_id}", headers=RENTER).json()
    first = client.post(path + "/cancel", headers=RENTER)
    assert first.status_code == 200
    assert (first.json()["status"], first.json()["failureCode"]) == ("cancelled", "wallet_cancelled")
    assert client.post(path + "/cancel", headers=RENTER).json() == first.json()
    assert client.get(f"/api/requests/{request_id}", headers=RENTER).json() == before
    assert before["nextAction"] == "wait_property"
    assert error_code(report(client, path), 409) == "payment_conflict"
    assert error_code(confirm_move_in(client), 409) == "payment_required"
    assert client.get("/api/me/residency", headers=RENTER).json()["credentialStatus"] == "not_started"
    assert create(client, request_id).json() == first.json()
    new_intent = create(client, request_id, key="retry-after-refusal")
    assert new_intent.status_code == 201 and new_intent.json()["memo"] != payment["memo"]
    assert not observed.is_set()


@pytest.mark.parametrize("mode,status,code", [
    ("revoked", 403, "agent_untrusted"),
    ("card_hash_mismatch", 403, "agent_untrusted"),
    ("registry_unavailable", 503, "registry_unavailable"),
])
def test_creation_checks_badge_only_for_bound_agent(payments, mode, status, code):
    client, _, _ = payments
    request_id = income_request(client)
    agent = bound_agent(client)
    client.app.state.zrent_service.badge_gate.mode = mode

    key = "pay-b02"
    renter_result = create(client, request_id, key=key, headers=RENTER)
    assert renter_result.status_code == 201

    agent_result = create(client, request_id, key=key, headers=agent)
    assert error_code(agent_result, status) == code
    assert agent_result.json()["error"]["retryable"] == (status == 503)
    assert agent_result.json()["error"]["nextAction"] == ("wait_service" if status == 503 else "none")

    listing = client.get("/api/payments", headers=RENTER, params={"leaseId": B02_DEMO_LEASE_ID})
    assert listing.status_code == 200
    assert listing.json() == {"items": [renter_result.json()]}


def bound_agent(client):
    session = "payments-runtime"
    response = client.post("/api/conversations", headers=RENTER, json={"runtimeSessionId": session})
    assert response.status_code == 201
    return {
        "X-ZRent-Service-Token": "payment-agent-demo",
        "X-ZRent-Runtime-Session-Id": session,
    }


def test_agent_can_prepare_but_cannot_report_or_cancel_wallet_action(payments):
    client, _, _ = payments
    request_id = income_request(client)
    agent = bound_agent(client)
    result = create(client, request_id, headers=agent)
    assert result.status_code == 201
    path = "/api/payments/" + result.json()["paymentId"]
    assert create(client, request_id).json() == result.json()
    assert error_code(report(client, path, headers=agent), 403) == "permission_denied"
    assert error_code(client.post(path + "/cancel", headers=agent), 403) == "permission_denied"


def test_feature_off_keeps_original_occupancy_flow(tmp_path):
    with TestClient(make_app(tmp_path, enabled=False)) as client:
        assert error_code(create(client, "not-verified"), 404) == "payments_disabled"
        assert error_code(client.get("/api/payments", params={"leaseId": B02_DEMO_LEASE_ID}, headers=RENTER), 404) == "payments_disabled"
        result = confirm_move_in(client)
        assert result.status_code == 200 and result.json()["credentialStatus"] == "pending_issuance"


def test_payments_cannot_be_enabled_on_mainnet(tmp_path):
    with TestClient(make_app(tmp_path, network="mainnet")) as client:
        assert not client.app.state.payments.enabled
        assert error_code(create(client, "not-verified"), 404) == "payments_disabled"


@pytest.mark.parametrize(("enabled", "network", "expected"), [
    (True, "testnet", True), (False, "testnet", False), (True, "mainnet", False),
])
def test_health_reports_effective_payment_switch_without_a_lease(tmp_path, enabled, network, expected):
    with TestClient(make_app(tmp_path, enabled=enabled, network=network)) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["paymentsEnabled"] is expected


def test_polling_recovers_persisted_submission_from_new_app(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    # Persist the submission without running a lifespan, as after a worker interruption.
    client = TestClient(app)
    request_id = income_request(client)
    payment = create(client, request_id).json()
    path = "/api/payments/" + payment["paymentId"]
    assert report(client, path).status_code == 202
    client.close()

    async def lookup(_client, url):
        assert url == STATUS_URL + TX
        return httpx.Response(200, json=final_transfer(payment), request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", lookup)
    monkeypatch.setattr(payment_service, "POLL_INTERVAL", 0.02)
    with TestClient(make_app(tmp_path)) as restarted:
        assert wait_until(restarted, path, "confirmed")["transactionHash"] == TX
