"""Test original Residence signing and its existing issuance and binding paths."""

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_bytes, token_urlsafe
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from pydantic import SecretStr
import pytest

from app.business.contracts import ClaimResidenceIssuanceBody, ResidenceIssuanceTracking, TrackResidenceIssuanceBody
from app.business.service import DomainError
from app.config import Settings
from app.db.seed_demo_residency import B02_DEMO_LEASE_ID, B02_DEMO_OCCUPANCY_ID, B02_DEMO_USER_ID, seed_b02_demo_lease
from app.issuer.record_residence import record_confirmed_testnet_issuance
from app.issuer.sign_commitments import Ed25519CommitmentSigner, verify_credential_proof
from app.main import create_app
from test_commitment_signing import HOLDER, POINT_HEX, _headers, _MemoryDatabase, _submission


ISSUE_ID = "issue_d50c21fcb5534f9c"
OPERATION_ID = "original-proof-test"
REGISTRY = 13234
PROOF_PATH = f"/api/internal/issuer/credential-issues/{ISSUE_ID}/commitment-proof"
PROOF_BODY = {
    "operationId": OPERATION_ID,
    "holderDid": f"did:ccd:testnet:pkc:{HOLDER.hex()}",
    "commitmentHex": POINT_HEX,
}
TRANSACTION_HASH = sha256(b"original commitment registration fixture").hexdigest()
POLICY = {"registryIndex": REGISTRY, "registrySubindex": 0, "network": "testnet", "scope": "parking_general"}


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:
    db = _MemoryDatabase()
    try:
        monkeypatch.setattr("app.main.Database", lambda _path: db)
        settings = Settings(
            zrent_issuer_service_token=SecretStr(token_urlsafe(32)),
            zrent_commitment_signer_enabled=False,
        )
        app = create_app(settings=settings)
        app.state.commitment_signer = Ed25519CommitmentSigner(token_bytes(32))
        tracker = app.state.residence_issuance
        seed_b02_demo_lease(db, tracker.catalog.community["id"])
        now = datetime.now(timezone.utc)
        with db.write_transaction() as conn:
            conn.execute("UPDATE occupancies SET confirmed_at = ? WHERE occupancy_id = ?", (now.isoformat(), B02_DEMO_OCCUPANCY_ID))
            conn.execute(
                """
                INSERT INTO credential_issues (issue_id, occupancy_id, holder_ref, status, created_at)
                SELECT ?, occupancy_id, holder_ref, 'pending_issuance', ?
                FROM occupancies JOIN leases USING (lease_id) WHERE occupancy_id = ?
                """,
                (ISSUE_ID, now.isoformat(), B02_DEMO_OCCUPANCY_ID),
            )
            conn.execute(
                "INSERT INTO credential_issuance_dispatches (issue_id, operation_id, expires_at) VALUES (?, ?, ?)",
                (ISSUE_ID, OPERATION_ID, (now + timedelta(minutes=10)).isoformat()),
            )
        yield app
    finally:
        db.anchor.close()


def _post_proof(app: FastAPI, **changes: str) -> Response:
    return TestClient(app).post(PROOF_PATH, json={**PROOF_BODY, **changes}, headers=_headers(app.state.residence_issuance))


def _submit(app: FastAPI) -> ResidenceIssuanceTracking:
    return app.state.residence_issuance.submit(ISSUE_ID, TrackResidenceIssuanceBody(
        holderRef="holder-demo-b02", operationId=OPERATION_ID,
        transactionHash=TRANSACTION_HASH, credentialPublicKey=HOLDER.hex(),
    ))


def test_original_proof_verifies_and_replay_audits_once(app: FastAPI) -> None:
    db = app.state.residence_issuance.db
    with db.write_transaction() as conn:
        conn.execute("UPDATE credential_issuance_dispatches SET expires_at = ?", (
            (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        ))
    response = _post_proof(app)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"credentialIssueId", "proof"}
    assert body["credentialIssueId"] == ISSUE_ID
    assert verify_credential_proof(
        app.state.commitment_signer.public_key, HOLDER, REGISTRY, 0,
        {"buildingId": bytes.fromhex(POINT_HEX)}, body["proof"],
    )
    replay = _post_proof(app)
    assert replay.status_code == 200
    assert replay.json() == body
    with db.read() as conn:
        events = conn.execute(
            "SELECT trace_id, operation_id, actor_type, event_type, outcome, metadata_json FROM audit_events",
        ).fetchall()
        assert [tuple(event) for event in events] == [
            (ISSUE_ID, OPERATION_ID, "issuer", "original_commitment.signed", "success", "{}"),
        ]
        assert not conn.execute("SELECT 1 FROM credential_issuance_replacements").fetchone()
        assert not conn.execute("SELECT 1 FROM credential_issue_receipts").fetchone()


def test_original_proof_rejects_unknown_issue(app: FastAPI) -> None:
    response = TestClient(app).post(
        PROOF_PATH.replace(ISSUE_ID, "unknown-issue"), json=PROOF_BODY, headers=_headers(app.state.residence_issuance),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found_or_not_owned"


def test_original_claim_retry_preserves_wallet_binding(app: FastAPI) -> None:
    tracker = app.state.residence_issuance
    assert _post_proof(app).status_code == 200
    replay = tracker.claim(ClaimResidenceIssuanceBody(holderRef="holder-demo-b02", operationId=OPERATION_ID))
    assert replay.job and replay.job.credentialIssueId == ISSUE_ID
    assert _post_proof(app, holderDid="did:ccd:testnet:pkc:" + "11" * 32).status_code == 409
    assert _post_proof(app, commitmentHex=POINT_HEX[:-2] + "00").status_code == 409
    with pytest.raises(DomainError) as error:
        tracker.submit(ISSUE_ID, TrackResidenceIssuanceBody(
            transactionHash=TRANSACTION_HASH, operationId=OPERATION_ID, holderRef="holder-demo-b02",
            credentialPublicKey="11" * 32,
        ))
    assert error.value.code == "issuance_conflict"
    assert _post_proof(app).status_code == 200
    assert _submit(app).trackingStatus == "pending"


def test_new_issuer_claim_can_resume_abandoned_wallet_setup(app: FastAPI) -> None:
    tracker = app.state.residence_issuance
    assert _post_proof(app).status_code == 200
    fresh = ClaimResidenceIssuanceBody(holderRef="holder-demo-b02", operationId="new-issuance-operation")
    assert tracker.claim(fresh).job is None
    with tracker.db.write_transaction() as conn:
        conn.execute("UPDATE credential_issuance_dispatches SET expires_at = ? WHERE issue_id = ?",
                     ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), ISSUE_ID))
    renter_headers = {"X-ZRent-User-Id": B02_DEMO_USER_ID}
    waiting = TestClient(app).get("/api/me/residency", headers=renter_headers).json()
    assert waiting["credentialStatus"] == "pending_issuance"
    assert waiting["issuanceStage"] == "issuer_claimed"
    assert tracker.claim(fresh).job is not None
    assert _post_proof(app).status_code == 409
    assert _post_proof(app, operationId=fresh.operationId, holderDid="did:ccd:testnet:pkc:" + "11" * 32).status_code == 200


@pytest.mark.parametrize("state", ["issued", "unconfirmed", "inactive", "expired", "not-started", "missing-room"])
def test_original_proof_requires_eligible_pending_issue(app: FastAPI, state: str) -> None:
    with app.state.residence_issuance.db.write_transaction() as conn:
        if state == "issued":
            conn.execute("UPDATE credential_issues SET status = 'issued' WHERE issue_id = ?", (ISSUE_ID,))
        elif state == "unconfirmed":
            conn.execute("UPDATE occupancies SET confirmed_at = NULL WHERE occupancy_id = ?", (B02_DEMO_OCCUPANCY_ID,))
        else:
            now = datetime.now(timezone.utc)
            lease_change = {
                "inactive": ("status = ?", "inactive"),
                "expired": ("ends_at = ?", (now - timedelta(hours=1)).isoformat()),
                "not-started": ("starts_at = ?", (now + timedelta(hours=1)).isoformat()),
                "missing-room": ("room_id = ?", "unknown-room"),
            }
            assignment, value = lease_change[state]
            conn.execute(f"UPDATE leases SET {assignment} WHERE lease_id = ?", (value, B02_DEMO_LEASE_ID))
    response = _post_proof(app)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "issuance_conflict"


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "mismatched"])
def test_original_proof_requires_matching_dispatch(app: FastAPI, missing: bool) -> None:
    if missing:
        with app.state.residence_issuance.db.write_transaction() as conn:
            conn.execute("DELETE FROM credential_issuance_dispatches WHERE issue_id = ?", (ISSUE_ID,))
    response = _post_proof(app, operationId=OPERATION_ID if missing else "different-operation")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "issuance_conflict"


def test_original_proof_blocks_pending_but_allows_rejected_submission(app: FastAPI) -> None:
    assert _submit(app).trackingStatus == "pending"
    response = _post_proof(app)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "issuance_conflict"
    tracker = app.state.residence_issuance
    pending, = tracker._claim_pending()
    tracker._apply_final_result(pending, _submission("reject", TRANSACTION_HASH, datetime.now(timezone.utc)))
    assert _post_proof(app).status_code == 200


@pytest.mark.parametrize(("field", "value"), [
    ("holderDid", "invalid-holder"),
    ("commitmentHex", "c0" + "00" * 47),
    ("operationId", "short"),
    ("operationId", "0" * 64),
    ("extraField", "unexpected-value"),
])
def test_original_proof_rejects_bad_input(app: FastAPI, field: str, value: str) -> None:
    response = _post_proof(app, **{field: value})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"
    assert value not in response.text


@pytest.mark.parametrize("availability", ["no-signer", "wrong-network"])
def test_original_proof_auth_precedes_signer_availability(app: FastAPI, availability: str) -> None:
    tracker = app.state.residence_issuance
    client = TestClient(app)
    assert client.get("/health").json()["residenceCommitmentSigningEnabled"] is True
    if availability == "no-signer":
        app.state.commitment_signer = None
    else:
        tracker.settings.zrent_concordium_network = "mainnet"

    health = client.get("/health").json()
    assert health["residenceCommitmentSigningEnabled"] is False
    assert health["residenceIssuerTrackingEnabled"] is (availability == "no-signer")
    for headers in ({}, {"X-ZRent-Issuer-Token": token_urlsafe(32)}):
        response = client.post(PROOF_PATH, json=PROOF_BODY, headers=headers)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "permission_denied"

    response = _post_proof(app)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "commitment_signer_unavailable"
    if availability == "wrong-network":
        replacement = client.post(
            PROOF_PATH.replace("/commitment-proof", "/replacement/commitment-proof"),
            json=PROOF_BODY, headers=_headers(tracker),
        )
        assert replacement.status_code == 403


def test_original_proof_self_verification_failure_does_not_audit(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.issuer.original_commitment.verify_credential_proof", lambda *_: False)
    response = _post_proof(app)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "commitment_signer_unavailable"
    with app.state.residence_issuance.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM audit_events").fetchone()


def test_unresolved_vault_reference_does_not_enable_issuance() -> None:
    cfg = Settings(zrent_issuer_service_token=SecretStr("@Microsoft.KeyVault(SecretUri=https://example.vault.azure.net/secrets/issuer)"))
    assert cfg.zrent_issuer_service_token is None
    assert cfg.residence_issuer_tracking_enabled is False


def test_original_transaction_finalization_creates_residence_binding(app: FastAPI) -> None:
    assert _post_proof(app).status_code == 200
    assert _submit(app).trackingStatus == "pending"
    tracker = app.state.residence_issuance
    pending, = tracker._claim_pending()
    expires = datetime.now(timezone.utc) + timedelta(days=1)
    tracker._apply_final_result(pending, _submission("success", TRANSACTION_HASH, expires))

    with tracker.db.read() as conn:
        issue = conn.execute("SELECT status FROM credential_issues WHERE issue_id = ?", (ISSUE_ID,)).fetchone()
        receipt = conn.execute(
            "SELECT transaction_hash, registry_index, registry_subindex FROM credential_issue_receipts WHERE issue_id = ?",
            (ISSUE_ID,),
        ).fetchone()
        submission = conn.execute(
            "SELECT status, registry_index, registry_subindex FROM credential_issuance_submissions WHERE transaction_hash = ?",
            (TRANSACTION_HASH,),
        ).fetchone()
        assert tuple(issue) == ("issued",)
        assert tuple(receipt) == (TRANSACTION_HASH, REGISTRY, 0)
        assert tuple(submission) == ("issued", REGISTRY, 0)
        binding, = app.state.zrent_service._residence_bindings(conn, B02_DEMO_USER_ID, POLICY, datetime.now(timezone.utc))
        assert (binding.issue_id, binding.building_id, binding.holder_key_hash) == (ISSUE_ID, "B02", sha256(HOLDER).hexdigest())
        assert binding.issue.registration_verified


def test_b02_replacement_cannot_backfill_second_receipt(app: FastAPI) -> None:
    # In-memory reconstruction of the 13178 receipt and issued 13234 replacement.
    tracker = app.state.residence_issuance
    original_tx = sha256(b"legacy B02 receipt fixture").hexdigest()
    now = datetime.now(timezone.utc)
    expiry = now + timedelta(days=1)
    assert record_confirmed_testnet_issuance(
        tracker.db, tracker.catalog, issue_id=ISSUE_ID, building_id="B02", transaction_hash=original_tx,
        registry_index=13178, registry_subindex=0, valid_until=expiry,
    )
    with tracker.db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO credential_issuance_replacements (
                replacement_id, issue_id, operation_id, holder_key_hash, commitment_digest, status,
                transaction_hash, valid_until, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'issued', ?, ?, ?, ?)
            """,
            (
                "rep_b06f2c4387d7422abd7f7ada66fc6ce6", ISSUE_ID, "fixture-legacy-replacement",
                sha256(HOLDER).hexdigest(), sha256(bytes.fromhex(POINT_HEX)).hexdigest(), TRANSACTION_HASH,
                expiry.isoformat(), now.isoformat(), now.isoformat(),
            ),
        )

    with pytest.raises(ValueError, match="already linked to a different receipt"):
        record_confirmed_testnet_issuance(
            tracker.db, tracker.catalog, issue_id=ISSUE_ID, building_id="B02", transaction_hash=TRANSACTION_HASH,
            registry_index=REGISTRY, registry_subindex=0, valid_until=expiry, registration_verified=True,
        )
    with pytest.raises(sqlite3.IntegrityError, match=r"credential_issue_receipts\.issue_id"):
        with tracker.db.write_transaction() as conn:
            conn.execute(
                "INSERT INTO credential_issue_receipts VALUES (?, ?, ?, 0, ?, ?)",
                (ISSUE_ID, TRANSACTION_HASH, REGISTRY, expiry.isoformat(), now.isoformat()),
            )
    with tracker.db.read() as conn:
        receipts = conn.execute(
            "SELECT transaction_hash, registry_index FROM credential_issue_receipts WHERE issue_id = ?", (ISSUE_ID,),
        ).fetchall()
        assert [tuple(receipt) for receipt in receipts] == [(original_tx, 13178)]
        assert app.state.zrent_service._residence_bindings(conn, B02_DEMO_USER_ID, POLICY, now) == []
