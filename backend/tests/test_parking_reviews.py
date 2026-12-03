"""HTTP coverage for Residence proofs and version-bound public reviews."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import sqlite3
import sys
from threading import Event
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.business import service as business_service
from app.business.contracts import NextAction
from app.config import Settings
from app.issuer.record_residence import record_confirmed_testnet_issuance
from app.main import create_app
from app.trust.badge import AgentBadgeGate
from app.zk.verifier import CryptoVerificationRejectedError, VerifierUnavailableError


REGISTRY = 13130
SUBINDEX = 3
HOLDER_KEY = "ab" * 32
HOLDER_HASH = hashlib.sha256(bytes.fromhex(HOLDER_KEY)).hexdigest()
RENTER = {"X-ZRent-User-Id": "tenant-b02"}
OTHER = {"X-ZRent-User-Id": "other-renter"}
PUBLIC_URL = "/api/communities/zrent-harbor/reviews"
DRAFT = {"communityId": "zrent-harbor", "body": "  The lobby was well maintained.  ", "tags": ["other"]}
ZONES = {zone: [f"{zone}{n:02}" for n in range(1, 3 if zone == "E" else 5)] for zone in "ABCDE"}
COMMUNITY = [building for group in ZONES.values() for building in group]


class ControlledVerifier:
    def __init__(self):
        self.responses = {}
        self.error = None
        self.calls = 0
        self.block = False
        self.entered = Event()
        self.release = Event()

    def wallet_presentation(self, proof, *, alteration=None):
        statement = {
            "id": f"did:ccd:testnet:sci:{REGISTRY}:{SUBINDEX}/credentialEntry/{HOLDER_KEY}",
            "type": ["Residence"],
            "statement": [deepcopy(proof["statement"])],
        }
        response = {
            "challenge": proof["challenge"],
            "block": "d" * 64,
            "credentialStatements": [statement],
        }
        if alteration:
            alteration(response, statement)
        token = uuid4().hex
        self.responses[token] = response
        return {"presentationContext": proof["challenge"], "testWalletProof": token}

    def verify(self, presentation):
        self.calls += 1
        if self.block:
            self.entered.set()
            assert self.release.wait(10), "test verifier was not released"
        if self.error is not None:
            raise self.error
        return deepcopy(self.responses[presentation["testWalletProof"]])


@pytest.fixture
def client(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(business_service, "_utc_now", lambda: now)
    config = Settings(
        _env_file=None,
        zrent_db_path=str(tmp_path / "residence.sqlite"),
        zrent_service_token="test-service-token",
        zrent_property_service_token=None,
        zrent_issuer_service_token=None,
        zrent_concordium_network="testnet",
        zrent_residence_registry_index=REGISTRY,
        zrent_residence_registry_subindex=SUBINDEX,
        zrent_challenge_ttl_seconds=600,
        zrent_request_ttl_seconds=1800,
    )
    app = create_app(settings=config, verifier=ControlledVerifier(), badge_gate=AgentBadgeGate())
    with TestClient(app) as client:
        seed_residence(client, room_id="B02", holder_key=HOLDER_KEY, suffix="b02")
        yield client


def service(client):
    return client.app.state.zrent_service


def seed_residence(client, *, room_id, holder_key, suffix):
    svc = service(client)
    now = business_service._utc_now()
    start = (now - timedelta(days=1)).isoformat()
    lease_end = (now + timedelta(days=10)).isoformat()
    credential_end = now + timedelta(days=20)
    lease_id, occupancy_id, issue_id, holder_ref = (
        f"{kind}-{suffix}" for kind in ("lease", "occ", "issue", "holder")
    )
    tx = hashlib.sha256(suffix.encode()).hexdigest()
    holder_hash = hashlib.sha256(bytes.fromhex(holder_key)).hexdigest()
    building = svc.catalog.get_room(room_id)["buildingId"]
    with svc.db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO leases (lease_id, property_id, user_id, room_id, holder_ref, status, starts_at, ends_at)
            VALUES (?, 'zrent-harbor', ?, ?, ?, 'active', ?, ?)
            """,
            (lease_id, RENTER["X-ZRent-User-Id"], room_id, holder_ref, start, lease_end),
        )
        conn.execute(
            "INSERT INTO occupancies (occupancy_id, lease_id, confirmed_at) VALUES (?, ?, ?)",
            (occupancy_id, lease_id, start),
        )
        conn.execute(
            """
            INSERT INTO credential_issues (issue_id, occupancy_id, holder_ref, status, created_at)
            VALUES (?, ?, ?, 'pending_issuance', ?)
            """,
            (issue_id, occupancy_id, holder_ref, start),
        )
        conn.execute(
            """
            INSERT INTO credential_issuance_submissions (
                transaction_hash, issue_id, building_id, holder_key_hash,
                registry_index, registry_subindex, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (tx, issue_id, building, holder_hash, REGISTRY, SUBINDEX, start),
        )
    assert record_confirmed_testnet_issuance(
        svc.db, svc.catalog, issue_id=issue_id, building_id=building, transaction_hash=tx,
        registry_index=REGISTRY, registry_subindex=SUBINDEX, valid_until=credential_end,
    )
    return lease_end


def create_request(client, action, target, *, headers=RENTER, key=None):
    return client.post(
        "/api/requests",
        headers={**headers, "Idempotency-Key": key or uuid4().hex},
        json={"action": action, "target": target},
    )


def parking(client, zone=None):
    result = create_request(client, "parking_general", {"zoneId": zone} if zone else {})
    assert result.status_code == 201, result.text
    return result.json()


def draft_review(client, **fields):
    result = client.post("/api/review-drafts", headers=RENTER, json={**DRAFT, **fields})
    assert result.status_code == 201, result.text
    return result.json()


def request_url(request_id):
    return f"/api/requests/{request_id}"


def consent(client, request_id, *, content_version=None, headers=RENTER, key=None):
    body = {"expectedVersion": 1}
    if content_version is not None:
        body["confirmedContentVersion"] = content_version
    return client.post(
        request_url(request_id) + "/consent",
        headers={**headers, "Idempotency-Key": key or uuid4().hex}, json=body,
    )


def challenge(client, request_id, *, content_version=None):
    confirmed = consent(client, request_id, content_version=content_version)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["nextAction"] == "open_wallet"
    result = client.get(request_url(request_id) + "/proof-request", headers=RENTER)
    assert result.status_code == 200, result.text
    return result.json()


def submit(client, request_id, *, presentation=None, outcome="presentation", headers=RENTER):
    body = {"outcome": outcome}
    if presentation is not None:
        body["presentation"] = presentation
    return client.post(request_url(request_id) + "/presentation", json=body, headers=headers)


def wallet_presentation(client, proof, **kwargs):
    return service(client).verifier.wallet_presentation(proof, **kwargs)


def publish(client, draft):
    rid = draft["requestId"]
    proof = challenge(client, rid, content_version=draft["draftVersion"])
    result = submit(client, rid, presentation=wallet_presentation(client, proof))
    assert result.status_code == 200, result.text
    assert (result.json()["proofStatus"], result.json()["businessStatus"]) == ("verified", "published")
    return result.json()


@pytest.mark.parametrize("zone", ["B", None], ids=["explicit-B", "default-B"])
def test_parking_b02_uses_same_residence_binding_and_frozen_zone(client, zone):
    req = parking(client, zone)
    assert req["data"]["zoneId"] == "B"
    assert set(req["data"]) == {"zoneId", "ruleVersion", "expiresAt"}
    proof = challenge(client, req["requestId"])
    assert len(bytes.fromhex(proof["challenge"])) == 32
    assert datetime.fromisoformat(proof["expiresAt"]) - business_service._utc_now() == timedelta(seconds=600)
    assert (proof["registryIndex"], proof["registrySubindex"], proof["network"], proof["credentialType"]) == (
        REGISTRY, SUBINDEX, "testnet", "Residence",
    )
    assert proof["statement"] == {"type": "AttributeInSet", "attributeTag": "buildingId", "set": ZONES["B"]}
    assert client.get(request_url(req["requestId"]) + "/proof-request", headers=RENTER).json() == proof
    result = submit(client, req["requestId"], presentation=wallet_presentation(client, proof)).json()
    assert (result["proofStatus"], result["businessStatus"], result["nextAction"]) == ("verified", "completed", "none")
    assert "receiptId" in result["data"]
    assert client.get(PUBLIC_URL).json()["items"] == []


def test_other_zone_keeps_its_own_set_and_no_qualification(client):
    req = parking(client, "A")
    proof = challenge(client, req["requestId"])
    assert proof["statement"]["set"] == ZONES["A"] and "B02" not in proof["statement"]["set"]
    result = submit(client, req["requestId"], outcome="proof_not_obtained").json()
    assert result["proofStatus"] == "proof_not_obtained"
    assert "receiptId" not in result["data"]
    assert service(client).verifier.calls == 0


@pytest.mark.parametrize("zone", list(ZONES))
def test_each_zone_is_catalog_derived(client, zone):
    proof = challenge(client, parking(client, zone)["requestId"])
    assert proof["statement"]["set"] == ZONES[zone]


def test_exclusive_is_disabled_without_falling_back(client):
    response = create_request(client, "parking_exclusive", {"zoneId": "B"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unsupported_action"
    assert "专属" in response.json()["error"]["message"]
    assert client.get("/api/requests", headers=RENTER).json()["items"] == []


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE occupancies SET confirmed_at = NULL",
        "UPDATE credential_issues SET status = 'pending_issuance'",
        "UPDATE credential_issue_receipts SET valid_until = '2000-01-01T00:00:00+00:00'",
        "UPDATE credential_issue_receipts SET transaction_hash = 'different-transaction'",
        "UPDATE credential_issue_receipts SET registry_subindex = 0",
        "UPDATE credential_issuance_submissions SET status = 'pending'",
        "UPDATE credential_issuance_submissions SET building_id = 'A01'",
        "UPDATE leases SET status = 'inactive'",
        "UPDATE leases SET ends_at = '2000-01-01T00:00:00+00:00'",
    ],
    ids=[
        "no-move-in", "pending", "expired-credential", "unbound-receipt", "wrong-receipt-subindex",
        "unconfirmed-submission", "wrong-building-binding", "inactive-lease", "expired-lease",
    ],
)
def test_trusted_lease_and_issuance_are_required(client, sql):
    with service(client).db.write_transaction() as conn:
        conn.execute(sql)
    response = create_request(client, "parking_general", {})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "residence_required"
    for action in (
        create_request(client, "parking_general", {"zoneId": "B"}),
        client.post("/api/review-drafts", headers=RENTER, json=DRAFT),
    ):
        assert action.status_code == 422 and action.json()["error"]["nextAction"] == "wait_property"


def test_absent_registry_configuration_closes_residence_paths(client):
    service(client).settings.zrent_residence_registry_index = None
    for response in (
        create_request(client, "parking_general", {}),
        client.post("/api/review-drafts", headers=RENTER, json=DRAFT),
    ):
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "issuer_unavailable"
    assert create_request(client, "income_precheck", {"roomId": "B02"}).status_code == 201


def test_unambiguous_default_and_retries_use_original_request(client):
    first = create_request(client, "parking_general", {}, key="default-zone")
    assert first.status_code == 201 and first.json()["data"]["zoneId"] == "B"
    second_room = next(room["roomId"] for room in service(client).catalog.rooms_list if room["buildingId"] == "A01")
    seed_residence(client, room_id=second_room, holder_key="cd" * 32, suffix="a01")
    retry = create_request(client, "parking_general", {}, key="default-zone")
    assert retry.status_code == 200 and retry.json() == first.json()
    assert create_request(client, "parking_general", {}).status_code == 422
    assert parking(client, "A")["data"]["zoneId"] == "A"
    conflict = create_request(client, "parking_general", {"zoneId": "A"}, key="default-zone")
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "idempotency_conflict"


def test_review_version_consent_independent_publication_and_privacy(client):
    tags = ["property_service", "facility_maintenance", "living_environment", "safety_parking", "other"]
    draft = draft_review(client, tags=[*tags, "other", "property_service"])
    rid = draft["requestId"]
    assert draft["draftVersion"] == 1 and draft["bodyPreview"] == DRAFT["body"]
    target = {"draftId": draft["draftId"], "draftVersion": 1}
    existing = create_request(client, "resident_review", target)
    assert existing.status_code == 200 and existing.json()["requestId"] == rid
    assert set(existing.json()["data"]) == {"draftId", "draftVersion", "communityId", "ruleVersion", "expiresAt"}
    assert client.get(PUBLIC_URL).json()["items"] == []
    assert consent(client, rid).status_code == 409
    assert consent(client, rid, content_version=2).status_code == 409
    assert client.get(request_url(rid) + "/proof-request", headers=RENTER).status_code == 409

    proof = challenge(client, rid, content_version=1)
    assert proof["statement"] == {"type": "AttributeInSet", "attributeTag": "buildingId", "set": COMMUNITY}
    assert len(COMMUNITY) == 18 and COMMUNITY[-2:] == ["E01", "E02"]
    payload = wallet_presentation(client, proof)
    response = submit(client, rid, presentation=payload)
    assert response.status_code == 200, response.text
    result = response.json()
    assert (result["proofStatus"], result["businessStatus"], result["nextAction"]) == ("verified", "published", "none")
    expected_until = (business_service._utc_now() + timedelta(days=10)).isoformat()
    assert client.get(PUBLIC_URL).json() == {
        "ok": True, "nextCursor": None, "items": [{
            "body": DRAFT["body"], "tags": tags, "verifiedAt": result["data"]["verifiedAt"],
            "validUntil": expected_until, "historical": False,
        }],
    }
    listing = client.get("/api/requests", headers=RENTER, params={"type": "resident_review"}).json()["items"]
    assert len(listing) == 1 and listing[0]["summary"] == "zrent-harbor 住户评价 · 第 1 版"
    with service(client).db.read() as conn:
        audit = " ".join(row["metadata_json"] for row in conn.execute("SELECT metadata_json FROM audit_events"))
        receipt = conn.execute("SELECT receipt_json FROM requests WHERE request_id = ?", (rid,)).fetchone()[0]
    for sensitive in (DRAFT["body"].strip(), HOLDER_KEY, HOLDER_HASH, proof["challenge"], payload["testWalletProof"]):
        assert sensitive not in audit
        assert sensitive not in receipt
        assert sensitive not in response.text
    assert submit(client, rid, presentation=payload).json()["error"]["code"] == "challenge_already_consumed"
    assert len(client.get(PUBLIC_URL).json()["items"]) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"tags": ["unknown"]},
        {"userId": "other"},
        {"draftId": "existing"},
        {"expectedVersion": 1},
        {"body": "   "},
        {"draftId": "existing", "expectedVersion": "1"},
    ],
)
def test_review_draft_rejects_undeclared_fields_bad_tags_and_partial_updates(client, change):
    response = client.post("/api/review-drafts", headers=RENTER, json={**DRAFT, **change})
    assert response.status_code == 422 and response.json()["error"]["code"] == "invalid_input"


@pytest.mark.parametrize(
    ("action", "target"),
    [
        ("parking_general", {"zoneId": "F"}),
        ("parking_general", {"zoneId": None}),
        ("parking_general", {"buildingId": "B02"}),
        ("parking_general", {"zoneId": "B", "registryIndex": REGISTRY}),
        ("resident_review", {"draftId": "drf_test", "draftVersion": "1"}),
        ("resident_review", {"draftId": "drf_test", "draftVersion": True}),
        ("resident_review", {"draftId": "drf_test", "draftVersion": 1, "body": "hidden"}),
        ("resident_review", {}),
    ],
)
def test_request_targets_are_strict(client, action, target):
    response = create_request(client, action, target)
    assert response.status_code == 422 and response.json()["error"]["code"] == "invalid_input"


def test_edit_invalidates_old_unfinished_challenge_and_requires_new_consent(client):
    draft = draft_review(client)
    old_id = draft["requestId"]
    old_proof = challenge(client, old_id, content_version=1)
    draft_url = f"/api/review-drafts/{draft['draftId']}"
    edit = {"expectedVersion": 1, "body": "Version two", "tags": ["living_environment"]}
    edited = client.patch(draft_url, json=edit, headers=RENTER)
    assert edited.status_code == 200, edited.text
    current = edited.json()
    assert (current["draftVersion"], current["bodyPreview"]) == (2, edit["body"])
    assert current["requestId"] != old_id
    request = client.get(request_url(old_id), headers=RENTER).json()
    assert request["proofStatus"] == "expired" and request["businessStatus"] == "stale_version"
    assert client.get(request_url(old_id) + "/proof-request", headers=RENTER).json()["error"]["code"] == "stale_version"
    assert submit(client, old_id, presentation=wallet_presentation(client, old_proof)).status_code == 409
    assert client.patch(draft_url, json=edit, headers=RENTER).status_code == 409
    assert create_request(client, "resident_review", {"draftId": draft["draftId"], "draftVersion": 1}).status_code == 409
    assert consent(client, current["requestId"], content_version=1).status_code == 409
    publish(client, current)
    assert [item["body"] for item in client.get(PUBLIC_URL).json()["items"]] == [edit["body"]]


def test_post_edit_tags_update_public_snapshot_and_cursor_is_stable(client, monkeypatch):
    first = draft_review(client, body="First publication")
    publish(client, first)
    update = {
        **DRAFT, "body": first["bodyPreview"], "tags": ["safety_parking"],
        "draftId": first["draftId"], "expectedVersion": 1,
    }
    changed = client.post("/api/review-drafts", headers=RENTER, json=update)
    assert changed.status_code == 200, changed.text
    revised = changed.json()
    assert revised["draftVersion"] == 2 and revised["requestId"] != first["requestId"]
    unchanged = client.post("/api/review-drafts", headers=RENTER, json={**update, "expectedVersion": 2})
    assert unchanged.json() == revised
    publish(client, revised)

    first_page = client.get(PUBLIC_URL, params={"limit": 1}).json()
    assert first_page["items"][0]["tags"] == ["safety_parking"]
    assert first_page["nextCursor"]
    publish(client, draft_review(client, body="Inserted before the next page"))
    second_page = client.get(PUBLIC_URL, params={"limit": 1, "cursor": first_page["nextCursor"]}).json()
    assert second_page["items"][0]["tags"] == ["other"]
    assert second_page["nextCursor"] is None
    assert client.get(PUBLIC_URL, params={"cursor": 0}).status_code == 422
    assert client.get("/api/communities/unknown/reviews").status_code == 404
    boundary = datetime.fromisoformat(second_page["items"][0]["validUntil"])
    monkeypatch.setattr(business_service, "_utc_now", lambda: boundary)
    assert all(item["historical"] for item in client.get(PUBLIC_URL).json()["items"])


@pytest.mark.parametrize(
    "alteration",
    [
        lambda response, row: response.update(challenge="f" * 64),
        lambda response, row: row.update(id=row["id"].replace(":13130:", ":99999:")),
        lambda response, row: row.update(id=row["id"].replace(":3/credentialEntry", ":0/credentialEntry")),
        lambda response, row: row.update(id=row["id"].replace(":testnet:", ":mainnet:")),
        lambda response, row: row.update(type=["SimulatedMonthlyIncome"]),
        lambda response, row: row["statement"][0].update(set=ZONES["A"]),
        lambda response, row: response["credentialStatements"].append(row),
        lambda response, row: row.update(id=row["id"].replace(HOLDER_KEY, "dc" * 32)),
    ],
    ids=["challenge", "registry", "subindex", "network", "type", "set", "multiple-credentials", "holder"],
)
def test_mismatched_verifier_evidence_never_creates_receipt(client, alteration):
    rid = parking(client, "B")["requestId"]
    proof = challenge(client, rid)
    payload = wallet_presentation(client, proof, alteration=alteration)
    rejected = submit(client, rid, presentation=payload)
    assert rejected.status_code == 200, rejected.text
    result = rejected.json()
    assert (result["proofStatus"], result["businessStatus"]) == ("verification_failed", "failed")
    assert "receiptId" not in result["data"]
    assert submit(client, rid, presentation=payload).json()["error"]["code"] == "challenge_already_consumed"
    assert client.get(PUBLIC_URL).json()["items"] == []


def test_matching_holder_cannot_establish_eligibility_for_other_zone(client):
    rid = parking(client, "A")["requestId"]
    proof = challenge(client, rid)
    result = submit(client, rid, presentation=wallet_presentation(client, proof)).json()
    assert result["proofStatus"] == "verification_failed" and "receiptId" not in result["data"]


def test_parking_proof_cannot_satisfy_review_challenge(client):
    parking_id = parking(client, "B")["requestId"]
    parking_proof = challenge(client, parking_id)
    parking_payload = wallet_presentation(client, parking_proof)
    assert submit(client, parking_id, presentation=parking_payload).json()["proofStatus"] == "verified"

    review_id = draft_review(client)["requestId"]
    review_proof = challenge(client, review_id, content_version=1)
    assert review_proof["challenge"] != parking_proof["challenge"]
    direct = submit(client, review_id, presentation=parking_payload)
    assert direct.status_code == 422 and direct.json()["error"]["code"] == "invalid_input"
    assert service(client).verifier.calls == 1

    wrapped = {**parking_payload, "presentationContext": review_proof["challenge"]}
    assert submit(client, review_id, presentation=wrapped).json()["proofStatus"] == "verification_failed"
    assert client.get(PUBLIC_URL).json()["items"] == []


def test_wallet_cancel_is_retryable_and_distinct_from_no_proof(client):
    rid = parking(client, "A")["requestId"]
    proof = challenge(client, rid)
    cancelled = submit(client, rid, outcome="user_cancelled").json()
    assert (cancelled["proofStatus"], cancelled["businessStatus"], cancelled["nextAction"]) == (
        "user_cancelled", "awaiting_proof", "open_wallet",
    )
    assert client.get(request_url(rid) + "/proof-request", headers=RENTER).json() == proof
    no_proof = submit(client, rid, outcome="proof_not_obtained").json()
    assert (no_proof["proofStatus"], no_proof["businessStatus"], no_proof["nextAction"]) == (
        "proof_not_obtained", "completed", "start_new_request",
    )
    assert "receiptId" not in no_proof["data"]
    assert submit(client, rid, outcome="user_cancelled").status_code == 409


def test_expired_challenge_is_not_regenerated_or_accepted(client, monkeypatch):
    rid = draft_review(client)["requestId"]
    proof = challenge(client, rid, content_version=1)
    expires = datetime.fromisoformat(proof["expiresAt"])
    monkeypatch.setattr(business_service, "_utc_now", lambda: expires)
    for response in (
        client.get(request_url(rid) + "/proof-request", headers=RENTER),
        submit(client, rid, presentation=wallet_presentation(client, proof)),
        submit(client, rid, outcome="user_cancelled"),
    ):
        assert response.status_code == 410 and response.json()["error"]["code"] == "request_expired"
    assert client.get(request_url(rid), headers=RENTER).json()["proofStatus"] == "expired"
    assert client.get(PUBLIC_URL).json()["items"] == []
    assert service(client).verifier.calls == 0


@pytest.mark.parametrize("action", ["parking_general", "resident_review", "income_precheck"])
def test_verifier_service_error_persists_before_retry(client, action):
    if action == "resident_review":
        rid = draft_review(client)["requestId"]
        content_version = 1
    else:
        target = {"roomId": "B02"} if action == "income_precheck" else {}
        rid = create_request(client, action, target).json()["requestId"]
        content_version = None
    proof = challenge(client, rid, content_version=content_version)

    def match_income_response(response, row):
        row["id"] = f"did:ccd:testnet:sci:{proof['registryIndex']}:0/credentialEntry/{HOLDER_KEY}"
        row["type"] = [proof["credentialType"]]

    alteration = match_income_response if action == "income_precheck" else None
    payload = wallet_presentation(client, proof, alteration=alteration)
    svc = service(client)
    svc.verifier.error = VerifierUnavailableError("temporarily unavailable")
    unavailable = submit(client, rid, presentation=payload)
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["retryable"] is True
    assert unavailable.json()["error"]["code"] == "verifier_unavailable"
    status = client.get(request_url(rid), headers=RENTER).json()
    assert (status["proofStatus"], status["businessStatus"]) == ("service_error", "awaiting_proof")
    assert client.get(request_url(rid) + "/proof-request", headers=RENTER).json() == proof
    with svc.db.read() as conn:
        attempt = conn.execute("SELECT attempt_id, attempt_lease_until, consumed_at FROM proof_requests").fetchone()
        assert tuple(attempt) == (None, None, None)
    svc.verifier.error = None
    result = submit(client, rid, presentation=payload).json()
    assert result["proofStatus"] == "verified"
    assert result["nextAction"] == ("wait_property" if action == "income_precheck" else "none")


def test_crypto_verifier_rejection_is_terminal(client):
    rid = parking(client, "B")["requestId"]
    proof = challenge(client, rid)
    service(client).verifier.error = CryptoVerificationRejectedError("proof rejected")
    response = submit(client, rid, presentation=wallet_presentation(client, proof))
    assert response.json()["proofStatus"] == "verification_failed"
    assert client.get(request_url(rid) + "/proof-request", headers=RENTER).status_code == 409


def agent_headers(client, *, renter=RENTER):
    binding = client.post("/api/conversations", headers=renter, json={})
    assert binding.status_code == 201, binding.text
    return {
        "X-ZRent-Service-Token": service(client).settings.zrent_service_token,
        "X-ZRent-Runtime-Session-Id": binding.json()["runtimeSessionId"],
    }


def test_private_routes_enforce_owners_and_renter_only_consent(client):
    agent = agent_headers(client)
    draft = draft_review(client)
    rid = draft["requestId"]
    link = {"draftId": draft["draftId"], "draftVersion": 1}
    edit = {"body": "changed", "tags": [], "expectedVersion": 1}
    assert create_request(client, "parking_general", {}, headers={}).status_code == 401
    assert client.post("/api/review-drafts", json=DRAFT).status_code == 401
    assert create_request(client, "resident_review", link, headers=OTHER).status_code == 404
    assert client.get(request_url(rid), headers=OTHER).status_code == 404
    assert consent(client, rid, content_version=1, headers=OTHER).status_code == 404
    assert consent(client, rid, content_version=1, headers=agent).status_code == 403
    assert client.patch(f"/api/review-drafts/{draft['draftId']}", json=edit, headers=OTHER).status_code == 404
    assert client.patch(f"/api/review-drafts/{draft['draftId']}", json=edit, headers=agent).status_code == 403
    assert client.get("/api/requests", headers=OTHER).json()["items"] == []
    proof = challenge(client, rid, content_version=1)
    for headers, expected in ((OTHER, 404), (agent, 403)):
        assert client.get(request_url(rid) + "/proof-request", headers=headers).status_code == expected
        assert submit(client, rid, headers=headers, presentation=wallet_presentation(client, proof)).status_code == expected
    assert service(client).verifier.calls == 0
    assert client.get(PUBLIC_URL).status_code == 200


@pytest.mark.parametrize(
    ("badge", "status", "code"),
    [("revoked", 403, "agent_untrusted"), ("card_hash_mismatch", 403, "agent_untrusted"),
     ("registry_unavailable", 503, "registry_unavailable")],
)
def test_new_agent_write_paths_enforce_badge(client, badge, status, code):
    agent = agent_headers(client)
    linked = draft_review(client)
    target = {"draftId": linked["draftId"], "draftVersion": 1}
    update = {**DRAFT, "draftId": linked["draftId"], "expectedVersion": 1, "body": "agent edit"}
    active_parking = create_request(client, "parking_general", {}, headers=agent, key="previously-accepted")
    assert active_parking.status_code == 201
    service(client).badge_gate.mode = badge
    for response in (
        create_request(client, "parking_general", {}, headers=agent, key="previously-accepted"),
        create_request(client, "resident_review", target, headers=agent),
        client.post("/api/review-drafts", headers=agent, json=DRAFT),
        client.post("/api/review-drafts", headers=agent, json=update),
    ):
        assert response.status_code == status
        assert response.json()["error"]["code"] == code


def test_active_agent_can_save_draft_but_renter_consents(client):
    agent = agent_headers(client)
    first = client.post("/api/review-drafts", json=DRAFT, headers=agent)
    assert first.status_code == 201, first.text
    current = first.json()
    revision = client.post(
        "/api/review-drafts", headers=agent,
        json={**DRAFT, "draftId": current["draftId"], "expectedVersion": 1, "body": "Edited draft"},
    )
    assert revision.status_code == 200, revision.text
    request_id = revision.json()["requestId"]
    assert consent(client, request_id, content_version=2, headers=agent).status_code == 403
    publish(client, revision.json())


def test_concurrent_idempotent_parking_creates_one_request(client):
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = [
            workers.submit(create_request, client, "parking_general", {}, key="same-key") for _ in range(2)
        ]
        results = [future.result(timeout=10) for future in pending]
    assert sorted(response.status_code for response in results) == [200, 201]
    assert len({response.json()["requestId"] for response in results}) == 1
    assert len(client.get("/api/requests", headers=RENTER).json()["items"]) == 1


def test_concurrent_draft_saves_are_atomic_and_idempotent(client):
    headers = {**RENTER, "Idempotency-Key": "draft-key"}
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(client.post, "/api/review-drafts", headers=headers, json=DRAFT) for _ in range(2)]
        responses = [future.result(timeout=10) for future in futures]
    assert sorted(response.status_code for response in responses) == [200, 201]
    draft = responses[0].json()
    assert responses[1].json() == draft
    conflict = client.post("/api/review-drafts", headers=headers, json={**DRAFT, "body": "different"})
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "idempotency_conflict"

    url = f"/api/review-drafts/{draft['draftId']}"
    payloads = [{"expectedVersion": 1, "body": body, "tags": []} for body in ("first edit", "second edit")]
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(client.patch, url, headers=RENTER, json=payload) for payload in payloads]
        responses = [future.result(timeout=10) for future in futures]
    assert sorted(response.status_code for response in responses) == [200, 409]
    with service(client).db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM review_drafts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 2


def test_concurrent_same_proof_publishes_once(client):
    draft = draft_review(client)
    rid = draft["requestId"]
    proof = challenge(client, rid, content_version=1)
    wallet = wallet_presentation(client, proof)
    verifier = service(client).verifier
    verifier.block = True
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(submit, client, rid, presentation=wallet)
        try:
            assert verifier.entered.wait(5)
            concurrent = submit(client, rid, presentation=wallet)
            assert concurrent.status_code == 409 and concurrent.json()["error"]["code"] == "verification_in_progress"
            assert submit(client, rid, outcome="user_cancelled").status_code == 409
            assert client.get(PUBLIC_URL).json()["items"] == []
        finally:
            verifier.release.set()
        assert pending.result(timeout=10).json()["businessStatus"] == "published"
    assert submit(client, rid, presentation=wallet).status_code == 409
    assert verifier.calls == 1
    assert len(client.get(PUBLIC_URL).json()["items"]) == 1


@pytest.mark.parametrize("race", ["edit", "residency-invalidated", "challenge-expired", "attempt-expired"])
def test_verification_rechecks_review_residency_challenge_and_attempt_in_final_write(client, monkeypatch, race):
    draft = draft_review(client)
    rid = draft["requestId"]
    proof = challenge(client, rid, content_version=1)
    wallet = wallet_presentation(client, proof)
    svc = service(client)
    svc.verifier.block = True
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(submit, client, rid, presentation=wallet)
        try:
            assert svc.verifier.entered.wait(5)
            if race == "edit":
                response = client.patch(
                    f"/api/review-drafts/{draft['draftId']}", headers=RENTER,
                    json={"expectedVersion": 1, "body": "Changed during verification", "tags": []},
                )
                assert response.status_code == 200
            elif race == "residency-invalidated":
                with svc.db.write_transaction() as conn:
                    conn.execute("UPDATE credential_issues SET status = 'revoked'")
            elif race == "challenge-expired":
                deadline = datetime.fromisoformat(proof["expiresAt"])
                monkeypatch.setattr(business_service, "_utc_now", lambda: deadline)
            else:
                deadline = business_service._utc_now() + timedelta(seconds=30)
                monkeypatch.setattr(business_service, "_utc_now", lambda: deadline)
        finally:
            svc.verifier.release.set()
        result = pending.result(timeout=10)
    if race == "residency-invalidated":
        assert result.status_code == 200 and result.json()["proofStatus"] == "verification_failed"
    elif race == "challenge-expired":
        assert result.status_code == 410 and result.json()["error"]["code"] == "request_expired"
        assert client.get(request_url(rid), headers=RENTER).json()["proofStatus"] == "expired"
    else:
        assert result.status_code == 409 and result.json()["error"]["code"] == "stale_version"
    assert client.get(PUBLIC_URL).json()["items"] == []


def test_legacy_sqlite_proof_upgrades_with_subindex_zero(client):
    rid = create_request(client, "income_precheck", {"roomId": "B02"}).json()["requestId"]
    original = challenge(client, rid)
    svc = service(client)
    with sqlite3.connect(svc.settings.zrent_db_path) as conn:
        conn.executescript(
            """
            DROP TABLE reviews;
            DROP TABLE review_drafts;
            ALTER TABLE proof_requests RENAME TO proof_requests_current;
            CREATE TABLE proof_requests (
                proof_request_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL UNIQUE REFERENCES requests(request_id),
                challenge TEXT NOT NULL UNIQUE,
                registry_index INTEGER NOT NULL,
                credential_type TEXT NOT NULL,
                statement_json TEXT NOT NULL,
                network TEXT NOT NULL,
                attempt_id TEXT,
                attempt_lease_until TEXT,
                expires_at TEXT NOT NULL,
                consumed_at TEXT,
                created_at TEXT NOT NULL
            );
            INSERT INTO proof_requests
                SELECT proof_request_id, request_id, challenge, registry_index, credential_type, statement_json,
                       network, attempt_id, attempt_lease_until, expires_at, consumed_at, created_at
                FROM proof_requests_current;
            DROP TABLE proof_requests_current;
            """
        )

    with TestClient(create_app(settings=svc.settings, verifier=svc.verifier)) as migrated:
        assert migrated.get(request_url(rid) + "/proof-request", headers=RENTER).json() == original
        assert migrated.get(PUBLIC_URL).json()["items"] == []
        assert draft_review(migrated)["draftVersion"] == 1
        with service(migrated).db.read() as conn:
            assert conn.execute("SELECT registry_subindex FROM proof_requests").fetchone()[0] == 0


def test_next_actions_match_stage_one():
    assert [action.value for action in NextAction] == [
        "open_confirm_card", "open_wallet", "wait_property", "wait_service", "choose_another_room",
        "choose_another_slot", "refresh_request", "start_new_request", "check_operation", "open_entry_qr", "none",
    ]
