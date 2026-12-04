"""Track Residence replacements independently of the original issue and receipt."""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re
import sqlite3
from typing import Any
from uuid import uuid4

import httpx

from app.business.catalog import RoomCatalog
from app.business.service import DomainError
from app.config import Settings
from app.db.database import Database
from app.issuer.sign_commitments import (
    CommitmentSigner,
    CredentialProof,
    build_signed_message,
    create_credential_proof,
    verify_credential_proof,
)
from app.issuer.residence_registration import TESTNET_SUBMISSION_STATUS, finalized_registration


HOLDER_DID_PREFIX = "did:ccd:testnet:pkc:"
RESERVATION_TTL = timedelta(minutes=10)
_OPERATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}")
_SIGNING_MATERIAL_HEX = re.compile(r"(?:[0-9a-fA-F]{32}){2,4}")
SubmissionFetcher = Callable[[str], object]


def _fetch_submission(transaction_hash: str) -> object:
    response = httpx.get(TESTNET_SUBMISSION_STATUS + transaction_hash, timeout=4, trust_env=False)
    response.raise_for_status()
    return response.json()


def _hex_bytes(value: str, size: int, field: str) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]+", value) or len(value) != 2 * size:
        raise DomainError(422, "invalid_input", f"Invalid {field} format.")
    return bytes.fromhex(value)


def _validate_operation(operation_id: str) -> None:
    if (
        not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id)
        or _SIGNING_MATERIAL_HEX.fullmatch(operation_id)
    ):
        raise DomainError(422, "invalid_input", "operationId must be an opaque identifier.")


def _validate_trace(trace: object) -> None:
    if not isinstance(trace, list):
        raise ValueError("Expected a trace list.")
    for update in trace:
        if not isinstance(update, dict) or not isinstance(update.get("type"), str):
            raise ValueError("Expected a tagged trace entry.")
        address = update.get("address")
        events = update.get("events")
        if (
            not isinstance(update.get("receiveName"), str) or not isinstance(address, dict)
            or type(address.get("index")) is not int or type(address.get("subindex")) is not int
            or not isinstance(events, list)
        ):
            raise ValueError("Invalid trace update.")
        for encoded in (update.get("message"), *events):
            if not isinstance(encoded, str) or not re.fullmatch(r"[0-9a-fA-F]*", encoded):
                raise ValueError("Invalid trace hex.")
            bytes.fromhex(encoded)


def _conflict(message: str) -> DomainError:
    return DomainError(409, "issuance_conflict", message)


def signer_unavailable() -> DomainError:
    return DomainError(503, "commitment_signer_unavailable", "The commitment signer is unavailable.")


def _audit(
    conn: sqlite3.Connection, operation_id: str, replacement_id: str, event: str, outcome: str, timestamp: str,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_events
            (event_id, trace_id, operation_id, actor_type, event_type, outcome, metadata_json, created_at)
        VALUES (?, ?, ?, 'issuer', ?, ?, ?, ?)
        """,
        (uuid4().hex, replacement_id, operation_id, f"replacement.{event}", outcome, "{}", timestamp),
    )


class ReplacementService:
    def __init__(
        self, db: Database, catalog: RoomCatalog, settings: Settings, signer: CommitmentSigner | None,
        submission_fetcher: SubmissionFetcher | None = None,
    ) -> None:
        self.db = db
        self.catalog = catalog
        self.settings = settings
        self.signer = signer
        # The Residence registry comes from Settings (zrent_residence_registry_index,
        # default 13234). The replacement table lives in Database._init_schema.
        self.registry_index = settings.zrent_residence_registry_index
        self.registry_subindex = settings.zrent_residence_registry_subindex
        self._fetch = _fetch_submission if submission_fetcher is None else submission_fetcher

    def _require_eligible_issue(self, conn: sqlite3.Connection, issue_id: str, now: datetime) -> None:
        issue = conn.execute(
            """
            SELECT i.status AS issue_status, o.confirmed_at, l.status AS lease_status,
                   l.starts_at, l.ends_at, l.room_id
            FROM credential_issues i JOIN occupancies o USING (occupancy_id)
            JOIN leases l USING (lease_id)
            WHERE i.issue_id = ? AND l.property_id = ? AND i.holder_ref = l.holder_ref
            """,
            (issue_id, self.catalog.community["id"]),
        ).fetchone()
        if issue is None:
            raise DomainError(404, "not_found_or_not_owned", "The original credential issue was not found.")
        room = self.catalog.get_room(issue["room_id"])
        if (
            issue["issue_status"] != "issued" or issue["confirmed_at"] is None or issue["lease_status"] != "active"
            or not datetime.fromisoformat(issue["starts_at"]) <= now < datetime.fromisoformat(issue["ends_at"])
            or room is None or not room.get("buildingId")
        ):
            raise _conflict("The original credential issue is ineligible for replacement.")
        # The issue reference links the authorized building via the lease and catalog.
        # The supplied commitment has no cryptographic opening check at this stage.

    def create_replacement_and_sign(
        self, issue_id: str, operation_id: str, holder_did: str, commitment_hex: str,
    ) -> tuple[str, CredentialProof]:
        signer = self.signer
        if (
            signer is None or self.registry_index is None
            or self.settings.zrent_concordium_network != "testnet"
        ):
            raise signer_unavailable()
        _validate_operation(operation_id)
        if not isinstance(holder_did, str) or not holder_did.startswith(HOLDER_DID_PREFIX):
            raise DomainError(422, "invalid_input", "Invalid holderDid format.")
        holder_key = _hex_bytes(holder_did[len(HOLDER_DID_PREFIX):], 32, "holderDid")
        commitment = _hex_bytes(commitment_hex, 48, "commitmentHex")
        if commitment[0] & 0xC0 != 0x80:
            raise DomainError(422, "invalid_input", "Expected a compressed, finite commitment point.")

        commitments = {"buildingId": commitment}
        holder_hash = sha256(holder_key).hexdigest()
        digest = sha256(
            build_signed_message(holder_key, self.registry_index, self.registry_subindex, commitments),
        ).hexdigest()
        try:
            with self.db.write_transaction() as conn:
                now = datetime.now(timezone.utc)
                timestamp = now.isoformat()
                self._require_eligible_issue(conn, issue_id, now)
                conn.execute(
                    """
                    UPDATE credential_issuance_replacements SET status = 'expired', updated_at = ?
                    WHERE issue_id = ? AND status = 'awaiting_registration' AND transaction_hash IS NULL AND created_at <= ?
                    """,
                    (timestamp, issue_id, (now - RESERVATION_TTL).isoformat()),
                )
                previous = conn.execute(
                    "SELECT * FROM credential_issuance_replacements WHERE operation_id = ?", (operation_id,),
                ).fetchone()
                if previous is not None:
                    if (
                        previous["issue_id"] != issue_id or previous["holder_key_hash"] != holder_hash
                        or previous["commitment_digest"] != digest or previous["status"] == "expired"
                    ):
                        raise _conflict("The operation is already bound or its reservation has expired.")
                elif conn.execute(
                    """
                    SELECT 1 FROM credential_issuance_replacements
                    WHERE issue_id = ? AND status IN ('awaiting_registration', 'pending', 'issued')
                    """,
                    (issue_id,),
                ).fetchone() is not None:
                    raise _conflict("This issue already has an active or issued replacement.")

                try:
                    proof = create_credential_proof(
                        signer, holder_key, self.registry_index, self.registry_subindex, commitments,
                    )
                    verified = verify_credential_proof(
                        signer.public_key, holder_key, self.registry_index, self.registry_subindex,
                        commitments, proof,
                    )
                except Exception:
                    raise signer_unavailable() from None
                if not verified:
                    raise signer_unavailable()
                if previous is not None:
                    return previous["replacement_id"], proof

                replacement_id = f"rep_{uuid4().hex}"
                conn.execute(
                    """
                    INSERT INTO credential_issuance_replacements
                        (replacement_id, issue_id, operation_id, holder_key_hash, commitment_digest,
                         status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'awaiting_registration', ?, ?)
                    """,
                    (replacement_id, issue_id, operation_id, holder_hash, digest, timestamp, timestamp),
                )
                _audit(conn, operation_id, replacement_id, "created", "awaiting_registration", timestamp)
                _audit(conn, operation_id, replacement_id, "signed", "success", timestamp)
        except sqlite3.IntegrityError:
            raise _conflict("This replacement conflicts with an existing record.") from None
        return replacement_id, proof

    def _get_row(self, conn: sqlite3.Connection, issue_id: str, replacement_id: str) -> sqlite3.Row:
        row = conn.execute(
            """
            SELECT r.*, ? AS registry_index, ? AS registry_subindex
            FROM credential_issuance_replacements r JOIN credential_issues i USING (issue_id)
            JOIN occupancies o USING (occupancy_id) JOIN leases l USING (lease_id)
            WHERE r.issue_id = ? AND r.replacement_id = ? AND l.property_id = ?
            """,
            (self.registry_index, self.registry_subindex, issue_id, replacement_id, self.catalog.community["id"]),
        ).fetchone()
        if row is None:
            raise DomainError(404, "not_found_or_not_owned", "The credential replacement was not found.")
        return row

    def report_replacement_transaction(
        self, issue_id: str, replacement_id: str, operation_id: str, transaction_hash: str, credential_public_key: str,
    ) -> str:
        _validate_operation(operation_id)
        transaction_hash = _hex_bytes(transaction_hash, 32, "transactionHash").hex()
        holder_hash = sha256(_hex_bytes(credential_public_key, 32, "credentialPublicKey")).hexdigest()
        try:
            with self.db.write_transaction() as conn:
                now = datetime.now(timezone.utc)
                row = self._get_row(conn, issue_id, replacement_id)
                self._require_eligible_issue(conn, issue_id, now)
                if row["operation_id"] != operation_id or row["holder_key_hash"] != holder_hash:
                    raise _conflict("The operation or holder does not match the reservation.")
                if row["transaction_hash"] == transaction_hash:
                    return row["status"]
                if row["status"] not in ("awaiting_registration", "expired") or row["transaction_hash"] is not None:
                    raise _conflict("The replacement cannot accept this transaction.")
                if conn.execute(
                    """
                    SELECT 1 FROM credential_issuance_replacements
                    WHERE issue_id = ? AND replacement_id != ?
                      AND status IN ('awaiting_registration', 'pending', 'issued')
                    """,
                    (issue_id, replacement_id),
                ).fetchone() is not None:
                    raise _conflict("The replacement reservation has been superseded.")
                if conn.execute(
                    """
                    SELECT 1 FROM credential_issue_receipts WHERE transaction_hash = ?
                    UNION ALL
                    SELECT 1 FROM credential_issuance_submissions WHERE transaction_hash = ?
                    """,
                    (transaction_hash, transaction_hash),
                ).fetchone() is not None:
                    raise _conflict("The transaction is already recorded on an original issue.")
                timestamp = now.isoformat()
                conn.execute(
                    """
                    UPDATE credential_issuance_replacements
                    SET transaction_hash = ?, status = 'pending', updated_at = ? WHERE replacement_id = ?
                    """,
                    (transaction_hash, timestamp, replacement_id),
                )
                _audit(conn, operation_id, replacement_id, "reported", "pending", timestamp)
        except sqlite3.IntegrityError:
            raise _conflict("The transaction is already linked to another replacement.") from None
        return "pending"

    def _reconcile(self, row: sqlite3.Row) -> None:
        transaction_hash = row["transaction_hash"]
        try:
            result = self._fetch(transaction_hash)
        except Exception:
            return  # Lookup failures leave the reservation pending, without logging the response.
        if (
            not isinstance(result, dict) or result.get("status") != "finalized"
            or result.get("transactionHash") != transaction_hash or result.get("outcome") not in ("success", "reject")
        ):
            return
        expiry = None
        try:
            _validate_trace(result.get("trace"))
            if result["outcome"] == "success":
                # finalized_registration (residence_registration.py) is the
                # current-main equivalent of the worktree's _registration_expiry:
                # it matches registerCredential + the configured registry +
                # Residence event + holder hash and returns (holder key, expiry).
                registration = finalized_registration(
                    result, transaction_hash, row["registry_index"], row["registry_subindex"],
                    row["holder_key_hash"],
                )
                if registration is not None:
                    expiry = registration[1]
        except (ValueError, OverflowError, OSError):
            return
        with self.db.write_transaction() as conn:
            now = datetime.now(timezone.utc)
            timestamp = now.isoformat()
            issued = expiry is not None and expiry > now
            status = "issued" if issued else "rejected"
            updated = conn.execute(
                """
                UPDATE credential_issuance_replacements SET status = ?, valid_until = ?, updated_at = ?
                WHERE replacement_id = ? AND transaction_hash = ? AND status = 'pending'
                """,
                (status, expiry.isoformat() if issued else None, timestamp, row["replacement_id"], transaction_hash),
            )
            if updated.rowcount:
                event = "finalized" if issued else "rejected"
                _audit(conn, row["operation_id"], row["replacement_id"], event, status, timestamp)

    def get_replacement(self, issue_id: str, replacement_id: str) -> dict[str, Any]:
        with self.db.read() as conn:
            row = self._get_row(conn, issue_id, replacement_id)
        now = datetime.now(timezone.utc)
        if row["status"] == "awaiting_registration" and datetime.fromisoformat(row["created_at"]) + RESERVATION_TTL <= now:
            with self.db.write_transaction() as conn:
                conn.execute(
                    """
                    UPDATE credential_issuance_replacements SET status = 'expired', updated_at = ?
                    WHERE replacement_id = ? AND status = 'awaiting_registration' AND transaction_hash IS NULL
                    """,
                    (now.isoformat(), replacement_id),
                )
                row = self._get_row(conn, issue_id, replacement_id)
        if row["status"] == "pending":
            self._reconcile(row)
            with self.db.read() as conn:
                row = self._get_row(conn, issue_id, replacement_id)
        return {
            "replacementId": row["replacement_id"], "trackingStatus": row["status"],
            "transactionHash": row["transaction_hash"], "validUntil": row["valid_until"],
        }
