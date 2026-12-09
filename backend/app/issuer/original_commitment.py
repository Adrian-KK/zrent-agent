"""Sign wallet commitments for a claimed original Residence issuance."""

from datetime import datetime, timezone
from hashlib import sha256
import sqlite3

from app.audit.logger import write_audit_event
from app.business.catalog import RoomCatalog
from app.business.service import DomainError
from app.config import Settings
from app.db.database import Database
from app.issuer.replace_residence import HOLDER_DID_PREFIX, _hex_bytes, _validate_operation, signer_unavailable
from app.issuer.sign_commitments import (
    CommitmentSigner, CredentialProof, build_signed_message, create_credential_proof, verify_credential_proof,
)


SIGNED_EVENT = "original_commitment.signed"


class OriginalCommitmentService:
    def __init__(self, db: Database, catalog: RoomCatalog, settings: Settings, signer: CommitmentSigner) -> None:
        self.db = db
        self.catalog = catalog
        self.settings = settings
        self.signer = signer

    def _require_pending_issue(self, conn: sqlite3.Connection, issue_id: str, now: datetime) -> None:
        issue = conn.execute(
            """
            SELECT i.status AS issue_status, i.holder_ref, l.holder_ref AS lease_holder_ref,
                   o.confirmed_at, o.revoked_at, l.status AS lease_status, l.starts_at, l.ends_at, l.room_id
            FROM credential_issues i JOIN occupancies o USING (occupancy_id)
            JOIN leases l USING (lease_id)
            WHERE i.issue_id = ? AND l.property_id = ?
            """,
            (issue_id, self.catalog.community["id"]),
        ).fetchone()
        if issue is None:
            raise DomainError(404, "not_found_or_not_owned", "The original credential issue was not found.")
        room = self.catalog.get_room(issue["room_id"])
        if (
            issue["issue_status"] != "pending_issuance" or issue["holder_ref"] != issue["lease_holder_ref"]
            or issue["confirmed_at"] is None or issue["revoked_at"] is not None or issue["lease_status"] != "active"
            or not datetime.fromisoformat(issue["starts_at"]) <= now < datetime.fromisoformat(issue["ends_at"])
            or room is None or not room.get("buildingId")
        ):
            raise DomainError(409, "issuance_conflict", "The original credential issue is ineligible for signing.")

    def sign(self, issue_id: str, operation_id: str, holder_did: str, commitment_hex: str) -> CredentialProof:
        registry_index = self.settings.zrent_residence_registry_index
        registry_subindex = self.settings.zrent_residence_registry_subindex
        if registry_index is None or self.settings.zrent_concordium_network != "testnet":
            raise signer_unavailable()
        _validate_operation(operation_id)
        if not isinstance(holder_did, str) or not holder_did.startswith(HOLDER_DID_PREFIX):
            raise DomainError(422, "invalid_input", "Invalid holderDid format.")
        holder_key = _hex_bytes(holder_did[len(HOLDER_DID_PREFIX):], 32, "holderDid")
        commitment = _hex_bytes(commitment_hex, 48, "commitmentHex")
        if commitment[0] & 0xC0 != 0x80:
            raise DomainError(422, "invalid_input", "Expected a compressed, finite commitment point.")
        commitments = {"buildingId": commitment}
        digest = sha256(build_signed_message(holder_key, registry_index, registry_subindex, commitments)).hexdigest()

        with self.db.write_transaction() as conn:
            now = datetime.now(timezone.utc)
            self._require_pending_issue(conn, issue_id, now)
            dispatch = conn.execute(
                "SELECT signed_commitment_digest FROM credential_issuance_dispatches WHERE issue_id = ? AND operation_id = ?",
                (issue_id, operation_id),
            ).fetchone()
            if dispatch is None:
                raise DomainError(409, "issuance_conflict", "The operation does not match a claimed issuance.")
            if dispatch["signed_commitment_digest"] not in (None, digest):
                raise DomainError(409, "issuance_conflict", "This issuance operation is already bound to a wallet commitment.")
            if conn.execute(
                "SELECT 1 FROM credential_issuance_submissions WHERE issue_id = ? AND status = 'pending'",
                (issue_id,),
            ).fetchone() is not None:
                raise DomainError(409, "issuance_conflict", "An issuance transaction is already pending.")

            try:
                proof = create_credential_proof(self.signer, holder_key, registry_index, registry_subindex, commitments)
                verified = verify_credential_proof(
                    self.signer.public_key, holder_key, registry_index, registry_subindex, commitments, proof,
                )
            except Exception:
                raise signer_unavailable() from None
            if not verified:
                raise signer_unavailable()

            if dispatch["signed_commitment_digest"] is None:
                conn.execute(
                    """UPDATE credential_issuance_dispatches SET signed_holder_key_hash = ?, signed_commitment_digest = ?
                       WHERE issue_id = ? AND operation_id = ?""",
                    (sha256(holder_key).hexdigest(), digest, issue_id, operation_id),
                )
            if conn.execute(
                "SELECT 1 FROM audit_events WHERE event_type = ? AND operation_id = ?",
                (SIGNED_EVENT, operation_id),
            ).fetchone() is None:
                write_audit_event(
                    conn, trace_id=issue_id, operation_id=operation_id, actor_type="issuer",
                    event_type=SIGNED_EVENT, outcome="success", created_at=now.isoformat(),
                )
        return proof
