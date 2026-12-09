"""Comprehensive S1 acceptance & contract tests for ZRent FastAPI + SQLite backend."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from pydantic import SecretStr

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings
from app.db.database import Database
from app.db.seed_demo_residency import (
    B02_DEMO_LEASE_ID,
    B02_DEMO_OCCUPANCY_ID,
    B02_DEMO_USER_ID,
    seed_b02_demo_lease,
)
from app.issuer.record_residence import record_confirmed_testnet_issuance
from app.main import create_app
from app.trust.badge import AgentBadgeGate
from app.zk.verifier import (
    CryptoVerificationRejectedError,
    VerifierUnavailableError,
)


class FakeVerifier:
    def __init__(self, mode: str = "ok", *, registry_index: int = 13117) -> None:
        self.mode = mode
        self.credential_id = f"did:ccd:testnet:sci:{registry_index}:0/credentialEntry/" + "a" * 64
        self.calls: list[dict[str, Any]] = []

    def verify(self, presentation: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(presentation)
        if self.mode == "unavailable":
            raise VerifierUnavailableError("simulated 503")
        if self.mode == "crypto_reject":
            raise CryptoVerificationRejectedError("invalid signature")
        if self.mode == "wrong_registry":
            return {
                "challenge": presentation["presentationContext"],
                "block": "0xblock_bad",
                "credentialStatements": [
                    {
                        "id": "did:ccd:testnet:sci:99999:0/credentialEntry/" + "b" * 64,
                        "type": ["SimulatedMonthlyIncome"],
                        "statement": presentation["requestedStatement"],
                    }
                ],
            }
        return {
            "challenge": presentation["presentationContext"],
            "block": "0xblock_testnet_001",
            "credentialStatements": [
                {
                    "id": self.credential_id,
                    "type": ["SimulatedMonthlyIncome"],
                    "statement": presentation["requestedStatement"],
                }
            ],
        }


def make_client(
    tmp_path: Path,
    *,
    verifier: FakeVerifier | None = None,
    badge_mode: str = "active",
    challenge_ttl: int = 600,
    request_ttl: int = 1800,
    probing_limit: int = 10,
    registry_index: int = 13117,
    property_service_token: SecretStr | None = None,
) -> tuple[TestClient, Path, FakeVerifier]:
    db_file = tmp_path / "test_zrent.db"
    cfg = Settings(
        zrent_db_path=str(db_file),
        zrent_service_token="test-svc-token",
        zrent_property_service_token=property_service_token,
        zrent_challenge_ttl_seconds=challenge_ttl,
        zrent_request_ttl_seconds=request_ttl,
        zrent_probing_max_distinct_rooms_per_hour=probing_limit,
        zrent_income_registry_index=registry_index,
        zrent_agent_badge_mode=badge_mode,  # type: ignore[arg-type]
    )
    zk = verifier or FakeVerifier(registry_index=registry_index)
    gate = AgentBadgeGate(mode=badge_mode)  # type: ignore[arg-type]
    app = create_app(settings=cfg, verifier=zk, badge_gate=gate)
    return TestClient(app), db_file, zk


def test_direct_workspace_urls_keep_path_and_query_on_refresh(tmp_path: Path) -> None:
    client, _, _ = make_client(tmp_path)

    # Reproduce the deployment-7 entry mounting its pages after the API is created.
    def workspace(request: Request) -> HTMLResponse:
        return HTMLResponse("<main>ZRent</main>", headers={
            "X-Test-Path": request.url.path, "X-Test-Query": request.scope["query_string"].decode(),
        })

    for path in ("/", "/status", "/c03", "/b02"):
        client.app.add_api_route(path, workspace, methods=["GET", "HEAD"], include_in_schema=False)
    query = "requestId=req_example&tag=first&tag=second&note=a%2Bb"
    with client:
        for path in ("/precheck", "/precheck/", "/residency", "/residency/", "/c03", "/b02", "/status"):
            for method in ("GET", "HEAD"):
                response = client.request(method, f"{path}?{query}", follow_redirects=False)
                assert response.status_code == 200
                assert response.request.url.path == path
                assert response.headers["x-test-path"] == ("/status" if path.rstrip("/") in {"/precheck", "/residency"} else path)
                assert response.headers["x-test-query"] == query
                assert response.headers["content-type"].startswith("text/html")
        assert client.get("/api/unrecognized").status_code == 404


def test_property_confirms_b02_and_tenant_reads_issuance_status(tmp_path: Path) -> None:
    property_token = "local-property-test-token"
    client, db_path, _ = make_client(tmp_path, property_service_token=SecretStr(property_token))
    service = client.app.state.zrent_service
    seed_b02_demo_lease(service.db, service.catalog.community["id"])
    seed_b02_demo_lease(service.db, service.catalog.community["id"])

    renter = {"X-ZRent-User-Id": B02_DEMO_USER_ID}
    residency_path = "/api/me/residency"
    confirm_path = f"/api/property/occupancies/{B02_DEMO_OCCUPANCY_ID}/confirm"
    body = {"expectedVersion": 1}
    operation = {"Idempotency-Key": "confirm-b02-occupancy"}
    property_headers = {**operation, "X-ZRent-Property-Token": property_token}
    before = client.get(residency_path, headers=renter)
    assert before.status_code == 200
    assert before.json() == {
        "ok": True, "occupancyStatus": "not_confirmed", "credentialStatus": "not_started",
        "issuanceStage": None, "issuerTrackingEnabled": None, "registrationExplorerUrl": None,
        "roomId": None, "roomName": None, "buildingId": None, "zoneId": None,
    }

    assert client.post(confirm_path, headers={**renter, **operation}, json=body).status_code == 403
    binding = client.post(
        "/api/conversations",
        headers=renter,
        json={"runtimeSessionId": "b02-occupancy-runtime"},
    )
    assert binding.status_code == 201
    runtime = {
        "X-ZRent-Service-Token": "test-svc-token",
        "X-ZRent-Runtime-Session-Id": "b02-occupancy-runtime",
    }
    assert client.post(confirm_path, headers={**runtime, **operation}, json=body).status_code == 403
    assert client.post(
        confirm_path,
        headers={**operation, "X-ZRent-Property-Token": "wrong-token"},
        json=body,
    ).status_code == 403
    assert client.post(
        confirm_path, headers=property_headers, json={"expectedVersion": 3}
    ).json()["error"]["code"] == "stale_version"

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, confirm_path, headers=property_headers, json=body)
        retry = pool.submit(client.post, confirm_path, headers=property_headers, json=body)
    result = first.result()
    assert result.status_code == retry.result().status_code == 200
    saved = result.json()
    assert retry.result().json() == saved
    assert saved["version"] == 2
    assert saved["occupancyStatus"] == "confirmed"
    assert saved["credentialStatus"] == "pending_issuance"
    conflict = client.post(confirm_path, headers=property_headers, json={"expectedVersion": 2})
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "idempotency_conflict"

    after = client.get(residency_path, headers=renter)
    assert after.status_code == 200
    assert after.json() == {
        "ok": True, "occupancyStatus": "confirmed", "credentialStatus": "pending_issuance",
        "issuanceStage": "awaiting_issuer", "issuerTrackingEnabled": False, "registrationExplorerUrl": None,
        "roomId": "B02", "roomName": "河畔公寓 · 两居室", "buildingId": "B02", "zoneId": "B",
    }
    assert client.get(residency_path, headers=runtime).json() == after.json()
    assert client.get(residency_path, headers={"X-ZRent-User-Id": "another-renter"}).json() == before.json()

    restarted = TestClient(create_app(settings=Settings(zrent_db_path=str(db_path))))
    assert restarted.get(residency_path, headers=renter).json() == after.json()
    with Database(str(db_path)).read() as db:
        issues = db.execute(
            "SELECT issue_id, status, holder_ref FROM credential_issues WHERE occupancy_id = ?",
            (B02_DEMO_OCCUPANCY_ID,),
        ).fetchall()
        assert [tuple(row) for row in issues] == [(saved["credentialIssueId"], "pending_issuance", "holder-demo-b02")]
        assert db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type = 'property.occupancy_confirmed'"
        ).fetchone()[0] == 1

    receipt = {
        "issue_id": saved["credentialIssueId"],
        "building_id": "B02",
        "transaction_hash": "a" * 64,
        "registry_index": 13178,
        "registry_subindex": 0,
        "valid_until": datetime.now(timezone.utc) + timedelta(days=1),
    }
    with pytest.raises(ValueError, match="does not match this occupancy"):
        record_confirmed_testnet_issuance(service.db, service.catalog, **{**receipt, "building_id": "C03"})
    assert record_confirmed_testnet_issuance(service.db, service.catalog, **receipt)
    assert not record_confirmed_testnet_issuance(service.db, service.catalog, **receipt)
    with pytest.raises(ValueError, match="already linked"):
        record_confirmed_testnet_issuance(service.db, service.catalog, **{**receipt, "transaction_hash": "b" * 64})

    assert client.get(residency_path, headers=renter).json() == {
        "ok": True, "occupancyStatus": "confirmed", "credentialStatus": "issued",
        "issuanceStage": None, "issuerTrackingEnabled": None, "registrationExplorerUrl": None,
        "roomId": "B02", "roomName": "河畔公寓 · 两居室", "buildingId": "B02", "zoneId": "B",
    }
    assert client.get(residency_path, headers={"X-ZRent-User-Id": "another-renter"}).json() == before.json()
    with Database(str(db_path)).read() as db:
        issues = db.execute(
            """
            SELECT issue_id, status, transaction_hash
            FROM credential_issues JOIN credential_issue_receipts USING (issue_id)
            WHERE occupancy_id = ?
            """,
            (B02_DEMO_OCCUPANCY_ID,),
        ).fetchall()
        assert [tuple(row) for row in issues] == [(saved["credentialIssueId"], "issued", "a" * 64)]
        assert db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type = 'residence.issuance_recorded'"
        ).fetchone()[0] == 1


@pytest.mark.parametrize("lease_id,token,status,code", [
    ("unknown-lease", "lookup-property-test", 404, "not_found_or_not_owned"),
    (B02_DEMO_LEASE_ID, "wrong-token", 403, "permission_denied"),
    (None, "lookup-property-test", 422, "invalid_input"),
    ("", "lookup-property-test", 422, "invalid_input"),
])
def test_property_lookup_rejects_unknown_lease_invalid_token_and_empty_input(tmp_path, lease_id, token, status, code):
    client, _, _ = make_client(tmp_path, property_service_token=SecretStr("lookup-property-test"))
    service = client.app.state.zrent_service
    seed_b02_demo_lease(service.db, service.catalog.community["id"])
    response = client.get(
        "/api/property/occupancies", params={} if lease_id is None else {"lease_id": lease_id},
        headers={"X-ZRent-Property-Token": token},
    )
    assert response.status_code == status
    assert response.json()["error"]["code"] == code


def test_property_lookup_hides_occupancy_owned_by_another_property(tmp_path):
    client, _, _ = make_client(tmp_path, property_service_token=SecretStr("lookup-property-test"))
    service = client.app.state.zrent_service
    seed_b02_demo_lease(service.db, "other-property")
    response = client.get(
        "/api/property/occupancies", params={"lease_id": B02_DEMO_LEASE_ID},
        headers={"X-ZRent-Property-Token": "lookup-property-test"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found_or_not_owned"


def test_confirmed_residency_with_unknown_catalog_room_returns_null_room_fields(tmp_path, monkeypatch):
    client, _, _ = make_client(tmp_path, property_service_token=SecretStr("lookup-property-test"))
    service = client.app.state.zrent_service
    seed_b02_demo_lease(service.db, service.catalog.community["id"])
    response = client.post(
        f"/api/property/occupancies/{B02_DEMO_OCCUPANCY_ID}/confirm",
        headers={"X-ZRent-Property-Token": "lookup-property-test", "Idempotency-Key": "confirm-missing-room"},
        json={"expectedVersion": 1},
    )
    assert response.status_code == 200
    monkeypatch.delitem(service.catalog.rooms_by_id, "B02")
    residency = client.get("/api/me/residency", headers={"X-ZRent-User-Id": B02_DEMO_USER_ID})
    assert residency.status_code == 200
    assert residency.json() == {
        "ok": True, "occupancyStatus": "confirmed", "credentialStatus": "pending_issuance",
        "issuanceStage": "awaiting_issuer", "issuerTrackingEnabled": False, "registrationExplorerUrl": None,
        "roomId": None, "roomName": None, "buildingId": None, "zoneId": None,
    }


def test_retry_property_confirmation_recovers_missing_job_once_on_the_displayed_lease(tmp_path):
    token = "local-property-test"
    client, _, _ = make_client(tmp_path, property_service_token=SecretStr(token))
    renter = {"X-ZRent-User-Id": B02_DEMO_USER_ID}
    service = client.app.state.zrent_service
    seed_b02_demo_lease(service.db, service.catalog.community["id"])
    with service.db.write_transaction() as db:
        db.execute("""
            INSERT INTO leases SELECT 'older-lease', property_id, user_id, room_id, holder_ref, status,
                                      '2020-01-01', ends_at FROM leases WHERE lease_id = ?
        """, (B02_DEMO_LEASE_ID,))
        db.execute("INSERT INTO occupancies (occupancy_id, lease_id) VALUES ('older-occupancy','older-lease')")
    confirmation = client.post(
        f"/api/property/occupancies/{B02_DEMO_OCCUPANCY_ID}/confirm",
        headers={"X-ZRent-Property-Token": token, "Idempotency-Key": "test-recovery"},
        json={"expectedVersion": 1},
    ).json()
    status_path = "/api/me/residency"
    issue_path = status_path + "/issue"
    assert client.get("/health").json()["residenceIssuerTrackingEnabled"] is False
    assert client.post(issue_path, headers=renter, json={}).json()["issuanceStage"] == "awaiting_issuer"
    with service.db.write_transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM credential_issues").fetchone()[0] == 1
        assert not db.execute("SELECT confirmed_at FROM occupancies WHERE occupancy_id = 'older-occupancy'").fetchone()[0]
        db.execute("DELETE FROM credential_issues WHERE issue_id = ?", (confirmation["credentialIssueId"],))
    before = client.get(status_path, headers=renter).json()
    assert (before["occupancyStatus"], before["credentialStatus"]) == ("confirmed", "not_started")
    with ThreadPoolExecutor(max_workers=2) as pool:
        retries = list(pool.map(lambda _: client.post(issue_path, headers=renter, json={}), range(2)))
    assert all(response.status_code == 200 for response in retries)
    after = retries[0].json()
    assert after == retries[1].json() == client.get(status_path, headers=renter).json()
    assert after["credentialStatus"] == "pending_issuance" and after["issuanceStage"] == "awaiting_issuer"
    with service.db.read() as db:
        assert db.execute("SELECT COUNT(*) FROM credential_issues").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM credential_issue_receipts").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM credential_issuance_submissions").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM audit_events WHERE event_type = 'renter.residency_issuance_recovered'").fetchone()[0] == 1
        row = db.execute("SELECT version, confirmed_at FROM occupancies WHERE occupancy_id = ?", (B02_DEMO_OCCUPANCY_ID,)).fetchone()
        assert tuple(row) == (confirmation["version"], confirmation["confirmedAt"])


def test_issuer_reconciles_finalized_residence_and_retries_rejected_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from threading import Event
    from time import monotonic, sleep

    from app.issuer import track_residence

    issuer_token = "test-residence-issuer"
    property_token = "test-occupancy-property"
    registry_index = 13178
    failed_hash = "a" * 64
    successful_hash = "b" * 64
    holder_key = b"k" * 32
    expiry = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    arguments = holder_key + b"\x01" + b"\x00" * 8 + b"\x01" + int(expiry.timestamp() * 1000).to_bytes(8, "little")
    register_event = b"\xf9" + holder_key + b"\x00\x00\x00\x09Residence"
    can_finalize = Event()
    checked_success = Event()

    async def lookup(_client, url):
        transaction_hash = url.rsplit("/", 1)[1]
        result = {"status": "finalized", "transactionHash": transaction_hash, "outcome": "success"}
        if transaction_hash == failed_hash:
            # A successful transaction from a different registry must not activate the credential.
            registry = registry_index - 1
        else:
            assert transaction_hash == successful_hash
            if not checked_success.is_set():
                checked_success.set()
                # A partial lookup cannot activate the credential or authorize a second submission.
                return httpx.Response(200, json={**result, "trace": [None]}, request=httpx.Request("GET", url))
            if not can_finalize.is_set():
                result["status"] = "committed"
            registry = registry_index
        result["trace"] = [{
            "type": "updated",
            "receiveName": "credential_registry.registerCredential",
            "address": {"index": registry, "subindex": 0},
            "message": arguments.hex(),
            "events": [register_event.hex()],
        }]
        return httpx.Response(200, json=result, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", lookup)
    monkeypatch.setattr(track_residence, "POLL_INTERVAL", 0.02)
    db_path = tmp_path / "issuer-tracking.db"
    cfg = Settings(
        zrent_db_path=str(db_path),
        zrent_concordium_network="testnet",
        zrent_property_service_token=SecretStr(property_token),
        zrent_issuer_service_token=SecretStr(issuer_token),
        zrent_residence_registry_index=registry_index,
    )
    app = create_app(settings=cfg)
    service = app.state.zrent_service
    seed_b02_demo_lease(service.db, service.catalog.community["id"])

    with TestClient(app) as client:
        assert client.get("/health").json()["residenceIssuerTrackingEnabled"] is True
        property_headers = {"X-ZRent-Property-Token": property_token, "Idempotency-Key": "confirm-b02"}
        renter_headers = {"X-ZRent-User-Id": B02_DEMO_USER_ID}
        issuer_headers = {"X-ZRent-Issuer-Token": issuer_token}
        residency = "/api/me/residency"
        claim_endpoint = "/api/internal/issuer/credential-issues/claim"
        claim = {"holderRef": "holder-demo-b02", "operationId": "issuer-worker-b02"}
        assert client.post(claim_endpoint, headers=renter_headers, json=claim).status_code == 403
        assert client.post(claim_endpoint, headers=issuer_headers, json=claim).json()["job"] is None

        occupancy = client.post(
            f"/api/property/occupancies/{B02_DEMO_OCCUPANCY_ID}/confirm",
            headers=property_headers,
            json={"expectedVersion": 1},
        )
        assert occupancy.status_code == 200
        issue_id = occupancy.json()["credentialIssueId"]
        assert client.get(residency, headers=renter_headers).json()["issuanceStage"] == "awaiting_issuer"
        endpoint = f"/api/internal/issuer/credential-issues/{issue_id}/transaction"
        task = client.post(claim_endpoint, headers=issuer_headers, json=claim).json()["job"]
        assert task == {
            "credentialIssueId": issue_id, "holderRef": "holder-demo-b02", "buildingId": "B02",
            "registryIndex": registry_index, "registrySubindex": 0,
        }
        assert client.post(claim_endpoint, headers=issuer_headers, json=claim).json()["job"] == task
        assert client.get(residency, headers=renter_headers).json()["issuanceStage"] == "issuer_claimed"
        different_claim = {**claim, "operationId": "other-issuer-worker"}
        assert client.post(claim_endpoint, headers=issuer_headers, json=different_claim).json()["job"] is None

        data = {
            "holderRef": "holder-demo-b02",
            "credentialPublicKey": holder_key.hex(),
            "transactionHash": failed_hash,
            "operationId": claim["operationId"],
        }
        assert client.post(endpoint, headers=property_headers, json=data).status_code == 403
        assert client.post(endpoint, headers=renter_headers, json=data).status_code == 403
        assert client.post(endpoint, headers=issuer_headers, json={**data, "holderRef": "different-holder"}).status_code == 404
        assert client.post(endpoint, headers=issuer_headers, json={**data, "operationId": "other-worker"}).status_code == 409

        def submit(payload):
            response = client.post(endpoint, headers=issuer_headers, json=payload)
            assert response.status_code == 202
            assert response.json()["credentialIssueId"] == issue_id
            return response.json()["trackingStatus"]

        def wait_for_tracking(payload, expected):
            deadline = monotonic() + 3
            while monotonic() < deadline:
                if submit(payload) == expected:
                    return
                sleep(0.02)
            pytest.fail(f"Transaction tracking did not reach {expected}.")

        assert submit(data) == "pending"
        wait_for_tracking(data, "rejected")
        rejected = client.post(residency + "/issue", headers=renter_headers, json={}).json()
        assert rejected["credentialStatus"] == "pending_issuance" and rejected["issuanceStage"] == "registration_rejected"

        success = {**data, "transactionHash": successful_hash}
        assert submit(success) == "pending"
        assert checked_success.wait(3)
        pending = client.get(residency, headers=renter_headers).json()
        assert pending["issuerTrackingEnabled"] and pending["issuanceStage"] == "awaiting_finality"
        assert pending["registrationExplorerUrl"] is None
        assert client.post(endpoint, headers=issuer_headers, json={**success, "transactionHash": "c" * 64}).status_code == 409
        can_finalize.set()

        wait_for_tracking(success, "issued")
        assert submit(success) == "issued"
        issued = client.get(residency, headers=renter_headers).json()
        assert issued["credentialStatus"] == "issued"
        assert issued["registrationExplorerUrl"] == f"https://ccdexplorer.io/testnet/transaction/{successful_hash}"
        other = client.get(residency, headers={"X-ZRent-User-Id": "other"}).json()
        assert other["credentialStatus"] == "not_started" and other["registrationExplorerUrl"] is None

    with service.db.read() as db:
        receipt = db.execute(
            "SELECT issue_id, transaction_hash, valid_until FROM credential_issue_receipts"
        ).fetchall()
        assert [tuple(row) for row in receipt] == [(issue_id, successful_hash, expiry.isoformat())]


def test_property_cannot_confirm_b02_after_lease_expiry(tmp_path: Path) -> None:
    property_token = "local-property-test-token"
    client, db_path, _ = make_client(tmp_path, property_service_token=SecretStr(property_token))
    service = client.app.state.zrent_service
    seed_b02_demo_lease(service.db, service.catalog.community["id"])
    with Database(str(db_path)).write_transaction() as db:
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        db.execute("UPDATE leases SET ends_at = ? WHERE room_id = 'B02'", (yesterday,))

    expired = client.post(
        f"/api/property/occupancies/{B02_DEMO_OCCUPANCY_ID}/confirm",
        headers={"X-ZRent-Property-Token": property_token, "Idempotency-Key": "expired-lease-confirm"},
        json={"expectedVersion": 1},
    )
    assert expired.status_code == 409
    assert expired.json()["error"]["code"] == "lease_not_active"
    with Database(str(db_path)).read() as db:
        assert db.execute("SELECT COUNT(*) FROM credential_issues").fetchone()[0] == 0


def test_catalog_layout_7_enum_and_floor_skips_villas(tmp_path: Path) -> None:
    client, _, _ = make_client(tmp_path)

    # Health check confirms both facilities & site access flags off by default (Decision 8B)
    h = client.get("/health").json()
    assert h["ok"] is True
    assert h["facilitiesEnabled"] is False
    assert h["siteAccessEnabled"] is False
    assert h["roomsLoaded"] == 34

    # Decision 1A: flat layout finds C03 directly
    r_flat = client.get("/api/rooms", params={"layout": "flat", "limit": 10})
    assert r_flat.status_code == 200
    flat_ids = {item["roomId"] for item in r_flat.json()["items"]}
    assert "C03" in flat_ids

    # Decision 1A: villa layout returns E01 and E02
    r_villa = client.get("/api/rooms", params={"layout": "villa", "limit": 10})
    assert r_villa.status_code == 200
    assert {item["roomId"] for item in r_villa.json()["items"]} == {"E01", "E02"}

    # Decision 1A: floor filter excludes villas (no floor field)
    r_floor = client.get("/api/rooms", params={"floorMin": 1, "limit": 50})
    assert r_floor.status_code == 200
    floor_ids = {item["roomId"] for item in r_floor.json()["items"]}
    assert "E01" not in floor_ids
    assert "E02" not in floor_ids
    assert len(floor_ids) == 32

    # Room detail returns official threshold
    b02 = client.get("/api/rooms/B02")
    assert b02.status_code == 200
    assert b02.json()["room"]["minimumMonthlyIncome"] == 20700


@pytest.mark.parametrize("registry_index", [13117, 13139])
def test_b02_positive_full_lifecycle_and_replay_protection(tmp_path: Path, registry_index: int) -> None:
    client, db_file, zk = make_client(tmp_path, registry_index=registry_index)

    # 1. Create renter conversation binding
    conv = client.post(
        "/api/conversations",
        headers={"X-ZRent-User-Id": "alice"},
        json={"runtimeSessionId": "rts_alice_1"},
    )
    assert conv.status_code == 201

    # 2. Agent creates income precheck draft for B02 with Idempotency-Key
    agent_headers = {
        "X-ZRent-Service-Token": "test-svc-token",
        "X-ZRent-Runtime-Session-Id": "rts_alice_1",
        "Idempotency-Key": "op_b02_001",
    }
    draft1 = client.post(
        "/api/requests",
        headers=agent_headers,
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    )
    assert draft1.status_code == 201
    d1 = draft1.json()
    req_id = d1["requestId"]
    assert d1["proofStatus"] == "not_started"
    assert d1["businessStatus"] == "awaiting_confirmation"
    assert d1["waitReason"] == "waiting_user"
    assert d1["nextAction"] == "open_confirm_card"
    assert d1["data"]["minimumMonthlyIncome"] == 20700

    # 3. Same operationId + same payload returns exact same requestId (200)
    draft_retry = client.post(
        "/api/requests",
        headers=agent_headers,
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    )
    assert draft_retry.status_code == 200
    assert draft_retry.json()["requestId"] == req_id

    # 4. Same operationId + different payload -> 409 idempotency_conflict
    conflict = client.post(
        "/api/requests",
        headers=agent_headers,
        json={"action": "income_precheck", "target": {"roomId": "C03"}},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"

    # 5. Agent is forbidden from signing Consent or fetching challenge or submitting presentation
    agent_consent = client.post(
        f"/api/requests/{req_id}/consent",
        headers=agent_headers,
        json={"expectedVersion": 1},
    )
    assert agent_consent.status_code == 403
    assert client.get(f"/api/requests/{req_id}/proof-request", headers=agent_headers).status_code == 403

    # 6. Renter records explicit Consent on authenticated page
    renter_headers = {"X-ZRent-User-Id": "alice"}
    consent = client.post(
        f"/api/requests/{req_id}/consent",
        headers={**renter_headers, "Idempotency-Key": "cns_b02_001"},
        json={"expectedVersion": 1},
    )
    assert consent.status_code == 200
    assert consent.json()["version"] == 2
    assert consent.json()["proofStatus"] == "awaiting_proof"
    assert consent.json()["waitReason"] == "waiting_wallet"
    assert consent.json()["nextAction"] == "open_wallet"

    # 7. Proof-request is read-only and never regenerates challenge on refresh
    pr1 = client.get(f"/api/requests/{req_id}/proof-request", headers=renter_headers)
    pr2 = client.get(f"/api/requests/{req_id}/proof-request", headers=renter_headers)
    assert pr1.status_code == 200 and pr2.status_code == 200
    assert pr1.json()["challenge"] == pr2.json()["challenge"]
    assert pr1.json()["registryIndex"] == registry_index
    assert pr1.json()["statement"]["lower"] == 20700

    # 8. Renter submits raw presentation directly -> verified
    raw_secret_marker = "RAW_ZK_PROOF_SECRET_SHOULD_NEVER_LEAK"
    submit = client.post(
        f"/api/requests/{req_id}/presentation",
        headers=renter_headers,
        json={
            "outcome": "presentation",
            "presentation": {
                "presentationContext": pr1.json()["challenge"],
                "requestedStatement": [pr1.json()["statement"]],
                "proofBlob": raw_secret_marker,
            },
        },
    )
    assert submit.status_code == 200
    body = submit.json()
    assert body["proofStatus"] == "verified"
    assert body["businessStatus"] == "completed"
    assert body["waitReason"] == "none"
    assert body["nextAction"] == "wait_property"
    assert raw_secret_marker not in str(body)

    # 9. Replay of the same challenge is rejected
    replay = client.post(
        f"/api/requests/{req_id}/presentation",
        headers=renter_headers,
        json={
            "outcome": "presentation",
            "presentation": {
                "presentationContext": pr1.json()["challenge"],
                "requestedStatement": [pr1.json()["statement"]],
            },
        },
    )
    assert replay.status_code == 409
    assert replay.json()["error"]["code"] == "challenge_already_consumed"

    # 10. Agent can read minimal status safely & audit table never stores raw proof
    status_resp = client.get(f"/api/requests/{req_id}", headers=agent_headers)
    assert status_resp.status_code == 200
    assert status_resp.json()["proofStatus"] == "verified"
    assert "challenge" not in status_resp.text
    assert raw_secret_marker not in status_resp.text

    conn = sqlite3.connect(db_file)
    audit_dump = str(conn.execute("SELECT * FROM audit_events").fetchall())
    conn.close()
    assert raw_secret_marker not in audit_dump


def test_c03_proof_not_obtained_user_cancelled_and_service_error(tmp_path: Path) -> None:
    zk = FakeVerifier()
    client, _, _ = make_client(tmp_path, verifier=zk)
    renter = {"X-ZRent-User-Id": "alice"}

    # C03 proof_not_obtained
    r1 = client.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_c03"},
        json={"action": "income_precheck", "target": {"roomId": "C03"}},
    ).json()
    req_c03 = r1["requestId"]
    client.post(
        f"/api/requests/{req_c03}/consent",
        headers={**renter, "Idempotency-Key": "cns_c03"},
        json={"expectedVersion": 1},
    )
    res_c03 = client.post(
        f"/api/requests/{req_c03}/presentation",
        headers=renter,
        json={"outcome": "proof_not_obtained"},
    )
    assert res_c03.status_code == 200
    assert res_c03.json()["proofStatus"] == "proof_not_obtained"
    assert res_c03.json()["nextAction"] == "choose_another_room"

    # User cancelled preserves challenge for retry
    r2 = client.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_b02_cancel"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    ).json()
    req_cancel = r2["requestId"]
    client.post(
        f"/api/requests/{req_cancel}/consent",
        headers={**renter, "Idempotency-Key": "cns_cancel"},
        json={"expectedVersion": 1},
    )
    cancelled = client.post(
        f"/api/requests/{req_cancel}/presentation",
        headers=renter,
        json={"outcome": "user_cancelled"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["proofStatus"] == "user_cancelled"
    assert cancelled.json()["nextAction"] == "open_wallet"
    assert client.get(f"/api/requests/{req_cancel}/proof-request", headers=renter).status_code == 200

    # Verifier 503 returns service_error and keeps challenge unconsumed
    zk.mode = "unavailable"
    pr = client.get(f"/api/requests/{req_cancel}/proof-request", headers=renter).json()
    err503 = client.post(
        f"/api/requests/{req_cancel}/presentation",
        headers=renter,
        json={
            "outcome": "presentation",
            "presentation": {
                "presentationContext": pr["challenge"],
                "requestedStatement": [pr["statement"]],
            },
        },
    )
    assert err503.status_code == 503
    assert err503.json()["error"]["code"] == "verifier_unavailable"
    assert client.get(f"/api/requests/{req_cancel}/proof-request", headers=renter).status_code == 200


def test_cross_renter_isolation_forbidden_fields_and_badge_gate(tmp_path: Path) -> None:
    client, _, _ = make_client(tmp_path)

    # Alice creates B02 draft
    alice_req = client.post(
        "/api/requests",
        headers={"X-ZRent-User-Id": "alice", "Idempotency-Key": "op_alice_1"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    ).json()["requestId"]

    # Bob cannot read, consent, or fetch proof-request -> uniform 404 not_found_or_not_owned
    bob = {"X-ZRent-User-Id": "bob"}
    r_bob = client.get(f"/api/requests/{alice_req}", headers=bob)
    assert r_bob.status_code == 404
    assert r_bob.json()["error"]["code"] == "not_found_or_not_owned"
    assert client.get("/api/requests", headers=bob).json()["items"] == []

    # Multi-select types[] (Decision 3 finalized) works cleanly
    r_multi = client.get(
        "/api/requests",
        headers={"X-ZRent-User-Id": "alice"},
        params=[("type", "income_precheck"), ("type", "facility_booking")],
    )
    assert r_multi.status_code == 200
    assert len(r_multi.json()["items"]) == 1

    # Forbidden extra fields (userId / threshold) rejected with 422
    bad_extra = client.post(
        "/api/requests",
        headers={"X-ZRent-User-Id": "alice", "Idempotency-Key": "op_bad"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}, "userId": "bob"},
    )
    assert bad_extra.status_code == 422
    assert bad_extra.json()["error"]["code"] == "invalid_input"

    bad_target_extra = client.post(
        "/api/requests",
        headers={"X-ZRent-User-Id": "alice", "Idempotency-Key": "op_bad_2"},
        json={"action": "income_precheck", "target": {"roomId": "B02", "threshold": 1}},
    )
    assert bad_target_extra.status_code == 422

    # Revoked Agent Badge blocks agent writes (403 agent_untrusted)
    client_revoked, _, _ = make_client(tmp_path / "revoked", badge_mode="revoked")
    client_revoked.post(
        "/api/conversations",
        headers={"X-ZRent-User-Id": "alice"},
        json={"runtimeSessionId": "rts_rev"},
    )
    r_rev = client_revoked.post(
        "/api/requests",
        headers={
            "X-ZRent-Service-Token": "test-svc-token",
            "X-ZRent-Runtime-Session-Id": "rts_rev",
            "Idempotency-Key": "op_rev",
        },
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    )
    assert r_rev.status_code == 403
    assert r_rev.json()["error"]["code"] == "agent_untrusted"


def test_wrong_registry_rejected_and_internal_operation_reconciliation(tmp_path: Path) -> None:
    zk = FakeVerifier(mode="wrong_registry")
    client, _, _ = make_client(tmp_path, verifier=zk)

    client.post(
        "/api/conversations",
        headers={"X-ZRent-User-Id": "alice"},
        json={"runtimeSessionId": "rts_reconcile"},
    )
    agent_headers = {
        "X-ZRent-Service-Token": "test-svc-token",
        "X-ZRent-Runtime-Session-Id": "rts_reconcile",
    }
    draft = client.post(
        "/api/requests",
        headers={**agent_headers, "Idempotency-Key": "op_reconcile_1"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    ).json()
    req_id = draft["requestId"]

    # Internal operation lookup finds committed write
    lookup = client.get(
        "/api/internal/agent/operations/op_reconcile_1",
        params={"action": "income_precheck"},
        headers=agent_headers,
    )
    assert lookup.status_code == 200
    assert lookup.json()["found"] is True
    assert lookup.json()["resourceId"] == req_id

    # Layer 2 business check rejects wrong registry sci:99999
    renter = {"X-ZRent-User-Id": "alice"}
    client.post(
        f"/api/requests/{req_id}/consent",
        headers={**renter, "Idempotency-Key": "cns_wr"},
        json={"expectedVersion": 1},
    )
    pr = client.get(f"/api/requests/{req_id}/proof-request", headers=renter).json()
    rejected = client.post(
        f"/api/requests/{req_id}/presentation",
        headers=renter,
        json={
            "outcome": "presentation",
            "presentation": {
                "presentationContext": pr["challenge"],
                "requestedStatement": [pr["statement"]],
            },
        },
    )
    assert rejected.status_code == 200
    assert rejected.json()["proofStatus"] == "verification_failed"
    assert rejected.json()["businessStatus"] == "failed"


def test_cors_preflight_allows_local_frontend(tmp_path: Path) -> None:
    client, _, _ = make_client(tmp_path)
    resp = client.options(
        "/api/rooms",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "X-ZRent-User-Id,Idempotency-Key",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_equal_to_threshold_and_mismatched_statement_boundary(tmp_path: Path) -> None:
    client, _, _ = make_client(tmp_path)
    renter = {"X-ZRent-User-Id": "alice"}

    # Exact lower == 20700 passes
    req1 = client.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_eq_1"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    ).json()["requestId"]
    client.post(
        f"/api/requests/{req1}/consent",
        headers={**renter, "Idempotency-Key": "cns_eq_1"},
        json={"expectedVersion": 1},
    )
    pr1 = client.get(f"/api/requests/{req1}/proof-request", headers=renter).json()
    assert pr1["statement"]["lower"] == 20700
    ok_res = client.post(
        f"/api/requests/{req1}/presentation",
        headers=renter,
        json={
            "outcome": "presentation",
            "presentation": {
                "presentationContext": pr1["challenge"],
                "requestedStatement": [pr1["statement"]],
            },
        },
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["proofStatus"] == "verified"

    # Tampered lower == 20699 fails Layer 2 business check
    req2 = client.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_eq_2"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    ).json()["requestId"]
    client.post(
        f"/api/requests/{req2}/consent",
        headers={**renter, "Idempotency-Key": "cns_eq_2"},
        json={"expectedVersion": 1},
    )
    pr2 = client.get(f"/api/requests/{req2}/proof-request", headers=renter).json()
    tampered_stmt = {**pr2["statement"], "lower": 20699}
    bad_res = client.post(
        f"/api/requests/{req2}/presentation",
        headers=renter,
        json={
            "outcome": "presentation",
            "presentation": {
                "presentationContext": pr2["challenge"],
                "requestedStatement": [tampered_stmt],
            },
        },
    )
    assert bad_res.status_code == 200
    assert bad_res.json()["proofStatus"] == "verification_failed"
    assert bad_res.json()["businessStatus"] == "failed"


def test_request_and_challenge_expiration_returns_410(tmp_path: Path) -> None:
    # 1. Expired draft request -> consent returns 410 request_expired
    client_exp_req, _, _ = make_client(tmp_path / "exp_req", request_ttl=-1)
    renter = {"X-ZRent-User-Id": "alice"}
    req_id = client_exp_req.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_exp_1"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    ).json()["requestId"]
    c_resp = client_exp_req.post(
        f"/api/requests/{req_id}/consent",
        headers={**renter, "Idempotency-Key": "cns_exp_1"},
        json={"expectedVersion": 1},
    )
    assert c_resp.status_code == 410
    assert c_resp.json()["error"]["code"] == "request_expired"

    # 2. Expired challenge -> proof-request & presentation return 410 request_expired
    client_exp_ch, _, _ = make_client(tmp_path / "exp_ch", challenge_ttl=-1)
    req_id2 = client_exp_ch.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_exp_2"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    ).json()["requestId"]
    client_exp_ch.post(
        f"/api/requests/{req_id2}/consent",
        headers={**renter, "Idempotency-Key": "cns_exp_2"},
        json={"expectedVersion": 1},
    )
    pr_exp = client_exp_ch.get(f"/api/requests/{req_id2}/proof-request", headers=renter)
    assert pr_exp.status_code == 410
    assert pr_exp.json()["error"]["code"] == "request_expired"

    sub_exp = client_exp_ch.post(
        f"/api/requests/{req_id2}/presentation",
        headers=renter,
        json={
            "outcome": "presentation",
            "presentation": {"presentationContext": "deadbeef", "requestedStatement": []},
        },
    )
    assert sub_exp.status_code == 410
    assert sub_exp.json()["error"]["code"] == "request_expired"


def test_original_card_expires_when_wallet_challenge_deadline_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 11, 29, 7, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.business.service._utc_now", lambda: now)
    client, _, verifier = make_client(tmp_path, challenge_ttl=60, request_ttl=1800)
    renter = {"X-ZRent-User-Id": "alice"}
    draft = client.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_c03_wallet_expiry"},
        json={"action": "income_precheck", "target": {"roomId": "C03"}},
    )
    assert draft.status_code == 201
    path = f"/api/requests/{draft.json()['requestId']}"
    consent = client.post(
        f"{path}/consent",
        headers={**renter, "Idempotency-Key": "cns_c03_wallet_expiry"},
        json={"expectedVersion": draft.json()["version"]},
    )
    assert consent.status_code == 200
    challenge = client.get(f"{path}/proof-request", headers=renter)
    assert challenge.status_code == 200
    assert datetime.fromisoformat(challenge.json()["expiresAt"]) < datetime.fromisoformat(
        draft.json()["data"]["expiresAt"]
    )

    waiting = client.get(path, headers=renter)
    assert waiting.status_code == 200
    assert waiting.json()["waitReason"] == "waiting_wallet"

    now += timedelta(seconds=60)
    rebuilt_card = client.get(path, headers=renter)
    assert rebuilt_card.status_code == 200
    expired = rebuilt_card.json()
    assert expired["requestId"] == draft.json()["requestId"]
    assert expired["cardRef"] == draft.json()["cardRef"]
    assert expired["version"] == consent.json()["version"] + 1
    assert expired["proofStatus"] == "expired"
    assert expired["businessStatus"] == "expired"
    assert expired["waitReason"] == "none"
    assert expired["nextAction"] == "start_new_request"

    # A late wallet callback must not replace the expired status.
    for outcome in ("proof_not_obtained", "user_cancelled"):
        late = client.post(f"{path}/presentation", headers=renter, json={"outcome": outcome})
        assert late.status_code == 410
        assert late.json()["error"]["code"] == "request_expired"
        assert late.json()["error"]["nextAction"] == "start_new_request"

    assert client.get(path, headers=renter).json() == expired
    assert verifier.calls == []


def test_stale_version_and_probing_rate_limit_429(tmp_path: Path) -> None:
    client, _, _ = make_client(tmp_path, probing_limit=2)
    renter = {"X-ZRent-User-Id": "alice"}

    # Stale version rejected with 409
    req1 = client.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_sv_1"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    ).json()["requestId"]
    stale = client.post(
        f"/api/requests/{req1}/consent",
        headers={**renter, "Idempotency-Key": "cns_sv_bad"},
        json={"expectedVersion": 99},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "stale_version"

    # Second distinct room allowed (reaches limit=2)
    r2 = client.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_sv_2"},
        json={"action": "income_precheck", "target": {"roomId": "C03"}},
    )
    assert r2.status_code == 201

    # Third distinct room triggers 429 anti-probing rate limit
    r3 = client.post(
        "/api/requests",
        headers={**renter, "Idempotency-Key": "op_sv_3"},
        json={"action": "income_precheck", "target": {"roomId": "A02"}},
    )
    assert r3.status_code == 429
    assert r3.json()["error"]["code"] == "rate_limited"


def test_conversation_run_concurrency_lock_and_cancel(tmp_path: Path) -> None:
    client, _, _ = make_client(tmp_path)
    renter = {"X-ZRent-User-Id": "alice"}

    conv_id = client.post("/api/conversations", headers=renter, json={}).json()["conversationId"]

    # First run starts (201 running)
    r1 = client.post(
        f"/api/conversations/{conv_id}/runs",
        headers=renter,
        json={"clientMessageId": "msg_1", "text": "查一下 B02", "stream": False},
    )
    assert r1.status_code == 201
    run_id = r1.json()["runId"]
    assert r1.json()["status"] == "running"

    # Retrying exact same clientMessageId while running -> 202 with same runId
    r1_retry = client.post(
        f"/api/conversations/{conv_id}/runs",
        headers=renter,
        json={"clientMessageId": "msg_1", "text": "查一下 B02", "stream": False},
    )
    assert r1_retry.status_code == 202
    assert r1_retry.json()["runId"] == run_id

    # Same clientMessageId with different text -> 409 idempotency_conflict
    r1_conflict = client.post(
        f"/api/conversations/{conv_id}/runs",
        headers=renter,
        json={"clientMessageId": "msg_1", "text": "查一下 C03", "stream": False},
    )
    assert r1_conflict.status_code == 409
    assert r1_conflict.json()["error"]["code"] == "idempotency_conflict"

    # New message while run_1 is active -> 409 run_in_progress
    r2 = client.post(
        f"/api/conversations/{conv_id}/runs",
        headers=renter,
        json={"clientMessageId": "msg_2", "text": "帮我预检", "stream": False},
    )
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "run_in_progress"

    # Cancel run_1 -> allows msg_2 to start cleanly
    cancelled = client.post(f"/api/conversations/{conv_id}/runs/{run_id}/cancel", headers=renter)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    r2_ok = client.post(
        f"/api/conversations/{conv_id}/runs",
        headers=renter,
        json={"clientMessageId": "msg_2", "text": "帮我预检", "stream": False},
    )
    assert r2_ok.status_code == 201


def test_restart_persistence_and_concurrent_idempotent_writes(tmp_path: Path) -> None:
    db_file = tmp_path / "persist_concurrent.db"
    cfg = Settings(zrent_db_path=str(db_file), zrent_service_token="test-svc-token")
    app1 = create_app(settings=cfg, verifier=FakeVerifier())
    client1 = TestClient(app1)
    renter = {"X-ZRent-User-Id": "alice"}

    # 8 concurrent threads race with the exact same Idempotency-Key
    def fire(_idx: int) -> tuple[int, str]:
        resp = client1.post(
            "/api/requests",
            headers={**renter, "Idempotency-Key": "op_race_same_key"},
            json={"action": "income_precheck", "target": {"roomId": "B02"}},
        )
        return resp.status_code, resp.json()["requestId"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fire, range(8)))

    request_ids = {rid for _, rid in results}
    statuses = [code for code, _ in results]
    assert len(request_ids) == 1
    assert statuses.count(201) == 1
    assert statuses.count(200) == 7
    only_request_id = next(iter(request_ids))

    # Simulate process restart: brand-new app instance reading the same SQLite file
    app2 = create_app(settings=cfg, verifier=FakeVerifier())
    client2 = TestClient(app2)
    recovered = client2.get(f"/api/requests/{only_request_id}", headers=renter)
    assert recovered.status_code == 200
    assert recovered.json()["requestId"] == only_request_id
    assert recovered.json()["data"]["roomId"] == "B02"

    conn = sqlite3.connect(db_file)
    row_count = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    conn.close()
    assert row_count == 1
