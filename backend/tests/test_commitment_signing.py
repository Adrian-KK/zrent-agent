"""Offline Q2 vector, replacement lifecycle, and issuer-only HTTP contract tests."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from secrets import token_bytes, token_urlsafe
import sqlite3
import sys
from threading import Barrier
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import httpx
from pydantic import SecretStr
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.commitment_routes import router
from app.business.catalog import RoomCatalog
from app.business.contracts import ErrorDetail, ErrorEnvelope
from app.business.service import DomainError
from app.config import Settings
from app.db.database import Database
from app.db.seed_demo_residency import B02_DEMO_OCCUPANCY_ID, seed_b02_demo_lease
from app.issuer import replace_residence
from app.issuer.replace_residence import ReplacementService
from app.issuer.sign_commitments import (
    CredentialProof,
    Ed25519CommitmentSigner,
    attribute_scalar,
    build_signed_message,
    create_credential_proof,
    load_signer_from_env,
    verify_credential_proof,
)
from app.issuer.track_residence import ResidenceIssuanceTracker


# Configured Residence registry for the service-level tests (13234:0, the new
# issuer replacing 13178:0). The pure-function research vectors above stay on
# 13178 because they verify the signed-message byte format against a known
# throwaway-key vector, not the configured registry.
REGISTRY = 13234
REGISTRY_SUBINDEX = 0
HOLDER = bytes.fromhex("1a45dab8bd6ba82c775c764df3dff5496c56744dfa5be12b0d4a7a4cd7e3d7c8")
ISSUER = bytes.fromhex("4088b93f2927948bb5a4546b954b26661cfed9f09d34a02343f3ea2d2a9687c7")
POINT_HEX = "af7cbe147db2a9c1fdcfaaef1ce048efb93f25edbded8e55815b89ca7fdfd4cd7160f71b98bb6b8d77f9c2afe97020d8"
POINT = bytes.fromhex(POINT_HEX)
SIGNED_BYTES = bytes.fromhex(
    "5745423349443a434f4d4d49544d454e54531a45dab8bd6ba82c775c764df3dff5496c56744dfa5be12b0d4a7a4cd7e3d7c8"
    "000000000000337a00000000000000000000000000000001000000000000000a6275696c64696e674964"
    "af7cbe147db2a9c1fdcfaaef1ce048efb93f25edbded8e55815b89ca7fdfd4cd7160f71b98bb6b8d77f9c2afe97020d8"
)
SIGNATURE = (
    "3f9dd138d0dc6748c9db5b32ef1bc6b515803f4ff3a016523f0c7ed098c04155da"
    "d93231b38b3c6163a40af1a0487f849aaabafea8edbbf60ab6ed58e53f3409"
)
PROOF = CredentialProof(
    proofPurpose="assertionMethod", proofValue=SIGNATURE, type="Ed25519Signature2020",
    verificationMethod="did:ccd:testnet:sci:13178:0/issuer",
)
HOLDER_DID = f"did:ccd:testnet:pkc:{HOLDER.hex()}"
ISSUE_ID = "issue-replacement-test"
OPERATION = "replacement-test-operation"
ORIGINAL_TX = "a1" * 32
TX = "b2" * 32
BASE_URL = f"/api/internal/issuer/credential-issues/{ISSUE_ID}/replacement"
SEED_ENV = "ZRENT_COMMITMENT_SIGNER_SEED_HEX"
SEED_FILE_ENV = "ZRENT_COMMITMENT_SIGNER_SEED_FILE"
KEY_ENV = "ZRENT_COMMITMENT_ISSUER_PUBLIC_KEY"


def _flip(value: bytes, offset: int = 0) -> bytes:
    return value[:offset] + bytes([value[offset] ^ 1]) + value[offset + 1:]


def test_research_sdk_vector() -> None:
    message = build_signed_message(HOLDER, 13178, 0, {"buildingId": POINT})
    assert len(message) == 140
    assert message == SIGNED_BYTES
    # The SDK verifies raw Ed25519 over this preimage. Check the published signature directly too.
    Ed25519PublicKey.from_public_bytes(ISSUER).verify(bytes.fromhex(SIGNATURE), message)
    assert verify_credential_proof(ISSUER, HOLDER, 13178, 0, {"buildingId": POINT}, PROOF)


@pytest.mark.parametrize("offset", [18, 57, 65, 82, 92, 139], ids=[
    "holder", "index", "subindex", "tag", "commitment-first-byte", "commitment-last-byte",
])
def test_research_signature_rejects_tampered_bytes(offset: int) -> None:
    with pytest.raises(InvalidSignature):
        Ed25519PublicKey.from_public_bytes(ISSUER).verify(bytes.fromhex(SIGNATURE), _flip(SIGNED_BYTES, offset))


def test_proof_verification_rejects_tampered_signature_and_wrong_key() -> None:
    changed = CredentialProof(**PROOF)
    changed["proofValue"] = _flip(bytes.fromhex(SIGNATURE)).hex()
    assert not verify_credential_proof(ISSUER, HOLDER, 13178, 0, {"buildingId": POINT}, changed)
    assert not verify_credential_proof(HOLDER, HOLDER, 13178, 0, {"buildingId": POINT}, PROOF)


@pytest.mark.parametrize(("holder", "index", "subindex"), [
    (_flip(HOLDER), 13178, 0), (HOLDER, 13179, 0), (HOLDER, 13178, 1),
], ids=["holder", "registry-index", "registry-subindex"])
def test_proof_verifier_rejects_wrong_holder_or_registry(holder: bytes, index: int, subindex: int) -> None:
    # Keep the method consistent with the supplied address to exercise signature verification.
    wrong_context = CredentialProof(**PROOF)
    wrong_context["verificationMethod"] = f"did:ccd:testnet:sci:{index}:{subindex}/issuer"
    assert not verify_credential_proof(ISSUER, holder, index, subindex, {"buildingId": POINT}, wrong_context)


def test_two_tags_are_sorted_with_utf8_byte_lengths() -> None:
    message = build_signed_message(HOLDER, 13178, 0, {"é": _flip(POINT), "buildingId": POINT})
    assert message == (
        SIGNED_BYTES[:66] + b"\x00" * 7 + b"\x02" + SIGNED_BYTES[74:]
        + b"\x00" * 7 + b"\x02" + "é".encode("utf-8") + _flip(POINT)
    )


@pytest.mark.parametrize(("holder", "index", "subindex", "point"), [
    (HOLDER[:-1], 13178, 0, POINT), (HOLDER, -1, 0, POINT), (HOLDER, 13178, -1, POINT),
    (HOLDER, 2**64, 0, POINT), (HOLDER, 13178, 0, POINT[:-1]),
])
def test_message_rejects_invalid_fields(holder: bytes, index: int, subindex: int, point: bytes) -> None:
    with pytest.raises(ValueError):
        build_signed_message(holder, index, subindex, {"buildingId": point})


def test_attribute_scalar_uses_utf8_length_and_right_alignment() -> None:
    assert attribute_scalar("B02") == b"\x03" + b"\x00" * 28 + b"B02"
    assert attribute_scalar("中") == b"\x03" + b"\x00" * 28 + "中".encode("utf-8")
    assert attribute_scalar("x" * 31) == b"\x1f" + b"x" * 31


@pytest.mark.parametrize("value", ["", "x" * 32, "中" * 11])
def test_attribute_scalar_rejects_invalid_length(value: str) -> None:
    with pytest.raises(ValueError):
        attribute_scalar(value)


@pytest.fixture
def signer() -> Ed25519CommitmentSigner:
    # Throwaway test key generated in memory, never submitted on-chain.
    return Ed25519CommitmentSigner(token_bytes(32))


def test_signer_derives_public_key_and_signs_deterministically() -> None:
    throwaway_key = Ed25519PrivateKey.generate()
    signer = Ed25519CommitmentSigner(throwaway_key.private_bytes_raw())
    assert signer.public_key == throwaway_key.public_key().public_bytes_raw()
    proof = create_credential_proof(signer, HOLDER, 13178, 0, {"buildingId": POINT})
    assert bytes.fromhex(proof["proofValue"]) == throwaway_key.sign(SIGNED_BYTES)
    assert proof == create_credential_proof(signer, HOLDER, 13178, 0, {"buildingId": POINT})


def test_signer_disabled_without_seed_config(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (SEED_ENV, SEED_FILE_ENV, KEY_ENV):
        monkeypatch.delenv(name, raising=False)
    assert load_signer_from_env() is None


def test_signer_loads_env_and_rejects_public_key_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    throwaway_key = Ed25519PrivateKey.generate()
    monkeypatch.delenv(SEED_FILE_ENV, raising=False)
    monkeypatch.setenv(SEED_ENV, throwaway_key.private_bytes_raw().hex())
    public_key = throwaway_key.public_key().public_bytes_raw()
    monkeypatch.setenv(KEY_ENV, public_key.hex())
    loaded = load_signer_from_env()
    assert loaded is not None and loaded.public_key == public_key
    monkeypatch.setenv(KEY_ENV, _flip(public_key).hex())
    with pytest.raises(ValueError, match="does not match"):
        load_signer_from_env()


def test_signer_supports_exclusive_file_source(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate the file read so the throwaway seed never goes to disk.
    throwaway_key = Ed25519PrivateKey.generate()
    monkeypatch.delenv(SEED_ENV, raising=False)
    monkeypatch.setenv(SEED_FILE_ENV, "unused-test-path")
    monkeypatch.setenv(KEY_ENV, throwaway_key.public_key().public_bytes_raw().hex())
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: throwaway_key.private_bytes_raw().hex() + "\n")
    assert load_signer_from_env() is not None
    monkeypatch.setenv(SEED_ENV, throwaway_key.private_bytes_raw().hex())
    with pytest.raises(ValueError, match="only one"):
        load_signer_from_env()


class _MemoryDatabase(Database):
    """Keep the shared-memory DB alive across the real read/write transaction helpers."""

    def __init__(self) -> None:
        self._uri = f"file:commitment-{uuid4().hex}?mode=memory&cache=shared"
        self.anchor = self._connect()
        super().__init__(":memory:")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._uri, uri=True, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn


@pytest.fixture
def tracker() -> Iterator[ResidenceIssuanceTracker]:
    db = _MemoryDatabase()
    settings = Settings(
        zrent_concordium_network="testnet", zrent_residence_registry_index=REGISTRY,
        zrent_issuer_service_token=SecretStr(token_urlsafe(32)),
    )
    catalog = RoomCatalog(settings.zrent_rooms_path)
    seed_b02_demo_lease(db, catalog.community["id"])
    now = datetime.now(timezone.utc)
    with db.write_transaction() as conn:
        conn.execute("UPDATE occupancies SET confirmed_at = ? WHERE occupancy_id = ?", (now.isoformat(), B02_DEMO_OCCUPANCY_ID))
        conn.execute(
            """
            INSERT INTO credential_issues (issue_id, occupancy_id, holder_ref, status, created_at)
            SELECT ?, occupancy_id, holder_ref, 'issued', ? FROM occupancies JOIN leases USING (lease_id)
            WHERE occupancy_id = ?
            """,
            (ISSUE_ID, now.isoformat(), B02_DEMO_OCCUPANCY_ID),
        )
        conn.execute(
            "INSERT INTO credential_issue_receipts VALUES (?, ?, ?, 0, ?, ?)",
            (ISSUE_ID, ORIGINAL_TX, REGISTRY, (now + timedelta(days=1)).isoformat(), now.isoformat()),
        )
    try:
        yield ResidenceIssuanceTracker(db, catalog, settings)
    finally:
        db.anchor.close()


def _unexpected_fetch(_transaction_hash: str) -> object:
    pytest.fail("Unexpected lookup of a replacement without an injected submission result.")


@pytest.fixture
def service(tracker: ResidenceIssuanceTracker, signer: Ed25519CommitmentSigner) -> ReplacementService:
    return ReplacementService(tracker.db, tracker.catalog, tracker.settings, signer, _unexpected_fetch)


def _create(service: ReplacementService, operation: str = OPERATION) -> tuple[str, CredentialProof]:
    return service.create_replacement_and_sign(ISSUE_ID, operation, HOLDER_DID, POINT_HEX)


def _report(service: ReplacementService, replacement_id: str, tx_hash: str = TX) -> str:
    return service.report_replacement_transaction(ISSUE_ID, replacement_id, OPERATION, tx_hash, HOLDER.hex())


def test_create_replays_and_persists_only_hashes(service: ReplacementService, signer: Ed25519CommitmentSigner) -> None:
    replacement_id, proof = _create(service)
    assert _create(service) == (replacement_id, proof)
    assert verify_credential_proof(signer.public_key, HOLDER, REGISTRY, REGISTRY_SUBINDEX, {"buildingId": POINT}, proof)
    with service.db.read() as conn:
        row = conn.execute("SELECT * FROM credential_issuance_replacements").fetchone()
        assert row["replacement_id"] == replacement_id
        assert row["holder_key_hash"] == sha256(HOLDER).hexdigest()
        assert row["commitment_digest"] == sha256(
            build_signed_message(HOLDER, REGISTRY, REGISTRY_SUBINDEX, {"buildingId": POINT}),
        ).hexdigest()
        assert row["status"] == "awaiting_registration"
        assert [event[0] for event in conn.execute("SELECT event_type FROM audit_events ORDER BY rowid")] == [
            "replacement.created", "replacement.signed",
        ]
        dump = "\n".join(conn.iterdump())
        for material in (HOLDER.hex(), POINT_HEX, proof["proofValue"], "commitmentHex", "proofValue", "randomness"):
            assert material not in dump


@pytest.mark.parametrize(("holder_did", "point_hex"), [
    (f"did:ccd:testnet:pkc:{_flip(HOLDER).hex()}", POINT_HEX), (HOLDER_DID, _flip(POINT, 47).hex()),
])
def test_operation_rejects_changed_holder_or_commitment(
    service: ReplacementService, holder_did: str, point_hex: str,
) -> None:
    _create(service)
    with pytest.raises(DomainError) as error:
        service.create_replacement_and_sign(ISSUE_ID, OPERATION, holder_did, point_hex)
    assert (error.value.status_code, error.value.code) == (409, "issuance_conflict")


@pytest.mark.parametrize(("holder_did", "point_hex", "operation"), [
    (HOLDER_DID.replace("testnet", "mainnet"), POINT_HEX, OPERATION),
    (HOLDER_DID[:-1], POINT_HEX, OPERATION), (HOLDER_DID, POINT_HEX[:-2], OPERATION),
    (HOLDER_DID, "gg" + POINT_HEX[2:], OPERATION), (HOLDER_DID, "00" + POINT_HEX[2:], OPERATION),
    (HOLDER_DID, "c0" + POINT_HEX[2:], OPERATION), (HOLDER_DID, POINT_HEX, "short"),
    (HOLDER_DID, POINT_HEX, "-bad-start"), (HOLDER_DID, POINT_HEX, "bad.operation"),
    (HOLDER_DID, POINT_HEX, "valid-looking\n"),
])
def test_create_rejects_invalid_input(service: ReplacementService, holder_did: str, point_hex: str, operation: str) -> None:
    with pytest.raises(DomainError) as error:
        service.create_replacement_and_sign(ISSUE_ID, operation, holder_did, point_hex)
    assert (error.value.status_code, error.value.code) == (422, "invalid_input")


@pytest.mark.parametrize("state", ["not-issued", "unconfirmed", "expired", "not-started", "inactive"])
def test_create_requires_eligible_original_issue(service: ReplacementService, state: str) -> None:
    now = datetime.now(timezone.utc)
    updates = {
        "not-issued": ("UPDATE credential_issues SET status = 'pending_issuance'", ()),
        "unconfirmed": ("UPDATE occupancies SET confirmed_at = NULL", ()),
        "expired": ("UPDATE leases SET ends_at = ?", ((now - timedelta(seconds=1)).isoformat(),)),
        "not-started": ("UPDATE leases SET starts_at = ?", ((now + timedelta(seconds=30)).isoformat(),)),
        "inactive": ("UPDATE leases SET status = 'inactive'", ()),
    }
    with service.db.write_transaction() as conn:
        conn.execute(*updates[state])
    with pytest.raises(DomainError) as error:
        _create(service)
    assert error.value.status_code == 409


def test_unverified_signature_cannot_persist(service: ReplacementService, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Ed25519CommitmentSigner, "sign", lambda *_args: b"\x00" * 64)
    with pytest.raises(DomainError) as error:
        _create(service)
    assert error.value.code == "commitment_signer_unavailable"
    with service.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM credential_issuance_replacements").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


def test_report_binds_operation_holder_and_transaction(service: ReplacementService) -> None:
    replacement_id, _ = _create(service)
    for operation, holder in ((OPERATION, _flip(HOLDER).hex()), ("another-operation", HOLDER.hex())):
        with pytest.raises(DomainError) as error:
            service.report_replacement_transaction(ISSUE_ID, replacement_id, operation, TX, holder)
        assert error.value.status_code == 409
    with pytest.raises(DomainError) as error:
        _report(service, replacement_id, ORIGINAL_TX)
    assert error.value.status_code == 409
    assert _report(service, replacement_id) == _report(service, replacement_id, TX.upper()) == "pending"
    with pytest.raises(DomainError) as error:
        _report(service, replacement_id, "c3" * 32)
    assert error.value.status_code == 409
    with service.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type = 'replacement.reported'").fetchone()[0] == 1


def _age_replacement(service: ReplacementService, replacement_id: str) -> None:
    old = datetime.now(timezone.utc) - timedelta(minutes=11)
    with service.db.write_transaction() as conn:
        conn.execute(
            "UPDATE credential_issuance_replacements SET created_at = ? WHERE replacement_id = ?",
            (old.isoformat(), replacement_id),
        )


@pytest.mark.parametrize("new_status", ["awaiting_registration", "pending", "issued"])
def test_late_report_rejects_superseded_reservation(service: ReplacementService, new_status: str) -> None:
    old_id, _ = _create(service)
    with pytest.raises(DomainError) as error:
        _create(service, "another-operation")
    assert error.value.status_code == 409
    _age_replacement(service, old_id)
    new_id, _ = _create(service, "another-operation")
    assert new_id != old_id
    if new_status != "awaiting_registration":
        with service.db.write_transaction() as conn:
            conn.execute(
                "UPDATE credential_issuance_replacements SET status = ?, transaction_hash = ? WHERE replacement_id = ?",
                (new_status, "c3" * 32, new_id),
            )
    with pytest.raises(DomainError, match="superseded") as error:
        _report(service, old_id)
    assert error.value.status_code == 409
    assert service.get_replacement(ISSUE_ID, old_id)["trackingStatus"] == "expired"
    with pytest.raises(DomainError) as error:
        _create(service)
    assert error.value.status_code == 409


def test_late_report_rejects_a_different_holder(service: ReplacementService) -> None:
    replacement_id, _ = _create(service)
    _age_replacement(service, replacement_id)
    assert service.get_replacement(ISSUE_ID, replacement_id)["trackingStatus"] == "expired"
    with pytest.raises(DomainError, match="holder") as error:
        service.report_replacement_transaction(ISSUE_ID, replacement_id, OPERATION, TX, _flip(HOLDER).hex())
    assert error.value.status_code == 409
    assert service.get_replacement(ISSUE_ID, replacement_id)["trackingStatus"] == "expired"


def test_pending_reservation_never_expires(service: ReplacementService) -> None:
    replacement_id, _ = _create(service)
    _report(service, replacement_id)
    _age_replacement(service, replacement_id)
    with pytest.raises(DomainError) as error:
        _create(service, "another-operation")
    assert error.value.status_code == 409
    assert _report(service, replacement_id) == "pending"


def test_report_rejects_hash_from_a_different_replacement(service: ReplacementService) -> None:
    old_id, _ = _create(service)
    assert _report(service, old_id) == "pending"
    with service.db.write_transaction() as conn:
        conn.execute("UPDATE credential_issuance_replacements SET status = 'rejected' WHERE replacement_id = ?", (old_id,))
    operation = "another-operation"
    new_id, _ = _create(service, operation)
    with pytest.raises(DomainError, match="another replacement") as error:
        service.report_replacement_transaction(ISSUE_ID, new_id, operation, TX, HOLDER.hex())
    assert error.value.status_code == 409
    assert _report(service, old_id) == "rejected"
    assert service.get_replacement(ISSUE_ID, new_id)["transactionHash"] is None


@pytest.mark.parametrize("original_status", ["pending", "issued", "rejected"])
def test_report_rejects_hash_from_original_submission_history(service: ReplacementService, original_status: str) -> None:
    replacement_id, _ = _create(service)
    with service.db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO credential_issuance_submissions
                (transaction_hash, issue_id, building_id, holder_key_hash, registry_index, registry_subindex, status, created_at)
            VALUES (?, ?, 'B02', ?, ?, 0, ?, ?)
            """,
            (TX, ISSUE_ID, sha256(HOLDER).hexdigest(), REGISTRY, original_status, datetime.now(timezone.utc).isoformat()),
        )
    with pytest.raises(DomainError, match="original issue") as error:
        _report(service, replacement_id)
    assert error.value.status_code == 409
    assert service.get_replacement(ISSUE_ID, replacement_id)["transactionHash"] is None


def test_simultaneous_distinct_operations_use_separate_connections(
    service: ReplacementService, signer: Ed25519CommitmentSigner, tmp_path: Path,
) -> None:
    path = str(tmp_path / "replacement.sqlite")
    first_db = Database(path)
    with service.db.read() as source, first_db.read() as destination:
        source.backup(destination)
    second_db = Database(path)
    services = [ReplacementService(db, service.catalog, service.settings, signer, _unexpected_fetch)
                for db in (first_db, second_db)]
    start = Barrier(2, timeout=5)

    def reserve(worker: int) -> int:
        start.wait()
        try:
            _create(services[worker], f"concurrent-{worker}")
        except DomainError as error:
            assert error.code == "issuance_conflict"
            return error.status_code
        return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reserve, range(2))) == [200, 409]
    with first_db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM credential_issuance_replacements").fetchone()[0] == 1


@pytest.mark.parametrize(("existing", "duplicate"), [("awaiting_registration", "pending"), ("issued", "issued")])
def test_partial_unique_indexes_enforce_each_limit(service: ReplacementService, existing: str, duplicate: str) -> None:
    _create(service)
    with service.db.write_transaction() as conn:
        conn.execute("UPDATE credential_issuance_replacements SET status = ?", (existing,))
        with pytest.raises(sqlite3.IntegrityError, match=r"UNIQUE constraint failed: .*\.issue_id"):
            conn.execute(
                """
                INSERT INTO credential_issuance_replacements
                    (replacement_id, issue_id, operation_id, holder_key_hash, commitment_digest, status, created_at, updated_at)
                SELECT 'rep_duplicate', issue_id, 'duplicate-operation', holder_key_hash, commitment_digest, ?, created_at, updated_at
                FROM credential_issuance_replacements
                """,
                (duplicate,),
            )


def _submission(scenario: str, tx_hash: str, expiry: datetime) -> dict:
    # Uses the original issuer tracker's submissionStatus fixture format.
    # The "success" address is the configured registry (13234); the "registry"
    # scenario uses the OLD registry (13178) as the wrong-registry case.
    holder = _flip(HOLDER) if scenario == "holder" else HOLDER
    validity = b"\x00" if scenario == "missing-validity" else b"\x01" + int(expiry.timestamp() * 1000).to_bytes(8, "little")
    message = holder + b"\x01" + b"\x00" * 8 + validity
    event = b"\xf9" + holder + b"\x00\x00\x00\x09Residence"
    return {
        "status": "committed" if scenario == "committed" else "finalized",
        "transactionHash": ORIGINAL_TX if scenario == "wrong-transaction" else tx_hash,
        "outcome": "reject" if scenario == "reject" else "success",
        "trace": [{
            "type": "updated",
            "receiveName": "credential_registry.registerCredential",
            "address": {"index": 13178 if scenario == "registry" else REGISTRY, "subindex": 0},
            "message": "malformed" if scenario == "malformed" else message.hex(),
            "events": ["00" if scenario == "event-mismatch" else event.hex()],
        }],
    }


@pytest.mark.parametrize("observed_expiry", [False, True], ids=["unobserved-deadline", "observed-expired-row"])
def test_late_report_recovers_and_reconciles(
    tracker: ResidenceIssuanceTracker, signer: Ed25519CommitmentSigner, observed_expiry: bool,
) -> None:
    expiry = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    service = ReplacementService(tracker.db, tracker.catalog, tracker.settings, signer,
                                 lambda tx_hash: _submission("success", tx_hash, expiry))
    replacement_id, _ = _create(service)
    _age_replacement(service, replacement_id)
    if observed_expiry:
        assert service.get_replacement(ISSUE_ID, replacement_id)["trackingStatus"] == "expired"
        with service.db.read() as conn:
            assert conn.execute("SELECT status FROM credential_issuance_replacements").fetchone()[0] == "expired"
    assert _report(service, replacement_id) == "pending"
    assert service.get_replacement(ISSUE_ID, replacement_id) == {
        "replacementId": replacement_id, "trackingStatus": "issued", "transactionHash": TX,
        "validUntil": expiry.isoformat(),
    }


@pytest.mark.parametrize("malformation", [
    "result", "trace", "entry", "type", "receiveName", "address", "address-index", "address-subindex",
    "message", "events", "event", "reject-trace",
])
def test_malformed_finalized_lookup_can_recover(
    tracker: ResidenceIssuanceTracker, signer: Ed25519CommitmentSigner, malformation: str,
) -> None:
    expiry = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    malformed = _submission("success", TX, expiry)
    update = malformed["trace"][0]
    if malformation == "result":
        malformed = []
    elif malformation == "trace":
        malformed["trace"] = {}
    elif malformation == "entry":
        malformed["trace"].append(None)
    elif malformation == "reject-trace":
        malformed["outcome"] = "reject"
        del malformed["trace"]
    elif malformation.startswith("address-"):
        update["address"][malformation.removeprefix("address-")] = True
    elif malformation == "event":
        update["events"].append("f")
    elif malformation == "message":
        update["message"] = "xyz"
    elif malformation in {"address", "type", "receiveName"}:
        del update[malformation]
    else:
        update["events"] = {}

    responses = iter([malformed, _submission("success", TX, expiry)])
    service = ReplacementService(tracker.db, tracker.catalog, tracker.settings, signer, lambda _tx: next(responses))
    replacement_id, _ = _create(service)
    assert _report(service, replacement_id) == "pending"
    assert service.get_replacement(ISSUE_ID, replacement_id)["trackingStatus"] == "pending"
    assert service.get_replacement(ISSUE_ID, replacement_id)["trackingStatus"] == "issued"


@pytest.mark.parametrize(("scenario", "status"), [
    ("success", "issued"), ("reject", "rejected"), ("missing-validity", "rejected"), ("lapsed", "rejected"),
    ("registry", "rejected"), ("holder", "rejected"), ("event-mismatch", "rejected"), ("committed", "pending"),
    ("malformed", "pending"), ("wrong-transaction", "pending"), ("network-error", "pending"),
])
def test_finality_status_and_original_record_isolation(
    tracker: ResidenceIssuanceTracker, signer: Ed25519CommitmentSigner, scenario: str, status: str,
) -> None:
    delta = timedelta(days=-1 if scenario == "lapsed" else 1)
    expiry = datetime.now(timezone.utc).replace(microsecond=0) + delta

    def fetch(tx_hash: str) -> object:
        if scenario == "network-error":
            raise httpx.ConnectError("Fake offline failure")
        return _submission(scenario, tx_hash, expiry)

    service = ReplacementService(tracker.db, tracker.catalog, tracker.settings, signer, fetch)
    replacement_id, _ = _create(service)
    _report(service, replacement_id)
    result = service.get_replacement(ISSUE_ID, replacement_id)
    assert result["trackingStatus"] == status
    assert result["validUntil"] == (expiry.isoformat() if status == "issued" else None)
    assert _report(service, replacement_id) == status
    with service.db.read() as conn:
        assert conn.execute("SELECT status FROM credential_issues WHERE issue_id = ?", (ISSUE_ID,)).fetchone()[0] == "issued"
        assert conn.execute("SELECT transaction_hash FROM credential_issue_receipts").fetchone()[0] == ORIGINAL_TX
    if status == "issued":
        with pytest.raises(DomainError) as error:
            _create(service, "another-operation")
        assert error.value.status_code == 409


def _app(tracker: ResidenceIssuanceTracker, signer: Ed25519CommitmentSigner | None) -> FastAPI:
    app = FastAPI()
    app.state.residence_issuance = tracker
    app.state.commitment_signer = signer
    app.include_router(router)

    @app.exception_handler(DomainError)
    async def domain_error(_request: Request, error: DomainError) -> JSONResponse:
        envelope = ErrorEnvelope(error=ErrorDetail(
            code=error.code, retryable=error.retryable, nextAction=error.next_action, message=error.message,
        ))
        return JSONResponse(status_code=error.status_code, content=envelope.model_dump(mode="json"))

    return app


def _headers(tracker: ResidenceIssuanceTracker) -> dict[str, str]:
    secret = tracker.settings.zrent_issuer_service_token
    assert secret is not None
    return {"X-ZRent-Issuer-Token": secret.get_secret_value()}


def _proof_body() -> dict[str, str]:
    return {"operationId": OPERATION, "holderDid": HOLDER_DID, "commitmentHex": POINT_HEX}


@pytest.mark.parametrize(("method", "route", "body"), [
    ("POST", "commitment-proof", _proof_body()),
    ("POST", "transaction", {"replacementId": "rep_" + "1" * 32, "operationId": OPERATION,
                             "transactionHash": TX, "credentialPublicKey": HOLDER.hex()}),
    ("GET", "rep_" + "1" * 32, None),
], ids=["sign", "report", "query"])
def test_http_auth_runs_before_disabled_signer_check(
    tracker: ResidenceIssuanceTracker, method: str, route: str, body: dict | None,
) -> None:
    with TestClient(_app(tracker, None)) as client:
        request = {"json": body} if body is not None else {}
        for headers in ({}, {"X-ZRent-Issuer-Token": token_urlsafe(32)}):
            response = client.request(method, f"{BASE_URL}/{route}", headers=headers, **request)
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "permission_denied"
        response = client.request(method, f"{BASE_URL}/{route}", headers=_headers(tracker), **request)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "commitment_signer_unavailable"


@pytest.mark.parametrize("size", [64, 96, 128])
def test_http_redacts_signing_material_shaped_operation_id(
    tracker: ResidenceIssuanceTracker, signer: Ed25519CommitmentSigner, caplog: pytest.LogCaptureFixture, size: int,
) -> None:
    synthetic = "a5" * (size // 2)
    with TestClient(_app(tracker, signer)) as client:
        headers = _headers(tracker)
        signed = client.post(f"{BASE_URL}/commitment-proof", headers=headers,
                             json={**_proof_body(), "operationId": synthetic})
        assert signed.status_code == 422
        reported = client.post(f"{BASE_URL}/transaction", headers=headers, json={
            "replacementId": "rep_" + "1" * 32, "operationId": synthetic, "transactionHash": TX,
            "credentialPublicKey": HOLDER.hex(),
        })
        assert reported.status_code == 422
    assert synthetic not in signed.text + reported.text + caplog.text
    with tracker.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM credential_issuance_replacements").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


def test_http_rejects_extra_fields_without_leaking_validation_input(
    tracker: ResidenceIssuanceTracker, signer: Ed25519CommitmentSigner, caplog: pytest.LogCaptureFixture,
) -> None:
    with TestClient(_app(tracker, signer)) as client:
        response = client.post(
            f"{BASE_URL}/commitment-proof", headers=_headers(tracker),
            json={**_proof_body(), "randomness": SIGNATURE, "proof": POINT_HEX, "seed": "test-only-redaction-marker"},
        )
        assert response.status_code == 422
        assert response.json() == {"ok": False, "error": {
            "code": "invalid_input", "retryable": False, "nextAction": "none",
            "message": "Invalid commitment replacement request.",
        }}
    response_and_logs = response.text + caplog.text
    for material in (POINT_HEX, SIGNATURE, HOLDER_DID, "commitmentHex", "randomness", "test-only-redaction-marker"):
        assert material not in response_and_logs
    with tracker.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


def test_http_sign_report_query(
    tracker: ResidenceIssuanceTracker, signer: Ed25519CommitmentSigner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    expiry = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    monkeypatch.setattr(replace_residence, "_fetch_submission", lambda tx_hash: _submission("success", tx_hash, expiry))
    with TestClient(_app(tracker, signer)) as client:
        headers = _headers(tracker)
        created = client.post(f"{BASE_URL}/commitment-proof", headers=headers, json=_proof_body())
        assert created.status_code == 200
        replacement_id = created.json()["replacementId"]
        proof = created.json()["proof"]
        assert verify_credential_proof(signer.public_key, HOLDER, REGISTRY, REGISTRY_SUBINDEX, {"buildingId": POINT}, proof)
        status_url = f"{BASE_URL}/{replacement_id}"
        assert client.get(status_url).status_code == 403
        assert client.get(f"{BASE_URL}/rep_missing", headers=headers).status_code == 404
        assert client.get(status_url, headers=headers).json() == {
            "replacementId": replacement_id, "trackingStatus": "awaiting_registration",
        }
        body = {
            "replacementId": replacement_id, "operationId": OPERATION, "transactionHash": TX,
            "credentialPublicKey": HOLDER.hex(),
        }
        assert client.post(f"{BASE_URL}/transaction", json=body).status_code == 403
        reported = client.post(f"{BASE_URL}/transaction", headers=headers, json=body)
        assert reported.status_code == 202
        assert reported.json() == {"credentialIssueId": ISSUE_ID, "replacementId": replacement_id, "trackingStatus": "pending"}
        queried = client.get(status_url, headers=headers)
        assert queried.status_code == 200
        assert queried.json() == {
            "replacementId": replacement_id, "trackingStatus": "issued", "transactionHash": TX,
            "validUntil": expiry.isoformat(),
        }
