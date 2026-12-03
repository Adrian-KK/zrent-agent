"""Record an independently confirmed Concordium testnet issuance from the local operator CLI."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from uuid import uuid4

from app.audit.logger import write_audit_event
from app.business.catalog import RoomCatalog
from app.config import Settings
from app.db.database import Database


def record_confirmed_testnet_issuance(
    db: Database,
    catalog: RoomCatalog,
    *,
    issue_id: str,
    building_id: str,
    transaction_hash: str,
    registry_index: int,
    registry_subindex: int,
    valid_until: datetime,
    registration_verified: bool = False,
) -> bool:
    """Attach a verified operator-supplied receipt. Return False for an identical retry."""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", transaction_hash):
        raise ValueError("Expected a 64-digit hexadecimal transaction hash.")
    if not (0 <= registry_index < 2**63 and 0 <= registry_subindex < 2**63):
        raise ValueError("Invalid Concordium registry address.")
    if valid_until.utcoffset() is None:
        raise ValueError("Credential expiry must include its time zone.")

    transaction_hash = transaction_hash.lower()
    expiry = valid_until.astimezone(timezone.utc).isoformat()
    receipt = (issue_id, transaction_hash, registry_index, registry_subindex, expiry)
    with db.write_transaction() as conn:
        issue = conn.execute(
            """
            SELECT i.status, i.holder_ref, l.holder_ref AS lease_holder_ref, l.room_id, o.revoked_at,
                   l.status AS lease_status, l.starts_at, l.ends_at
            FROM credential_issues i
            JOIN occupancies o USING (occupancy_id)
            JOIN leases l USING (lease_id)
            WHERE i.issue_id = ? AND l.property_id = ? AND o.confirmed_at IS NOT NULL
            """,
            (issue_id, catalog.community["id"]),
        ).fetchone()
        if issue is None:
            raise ValueError("No confirmed occupancy found for this credential issue.")
        room = catalog.get_room(issue["room_id"])
        if room is None or room["buildingId"] != building_id or issue["holder_ref"] != issue["lease_holder_ref"]:
            raise ValueError("The credential does not match this occupancy.")

        existing = conn.execute(
            """
            SELECT issue_id, transaction_hash, registry_index, registry_subindex, valid_until
            FROM credential_issue_receipts
            WHERE issue_id = ? OR transaction_hash = ?
            """,
            (issue_id, transaction_hash),
        ).fetchone()
        if existing is not None:
            if issue["status"] == "issued" and tuple(existing) == receipt:
                return False
            raise ValueError("The issue or transaction is already linked to a different receipt.")

        submissions = conn.execute(
            """
            SELECT issue_id, transaction_hash, status FROM credential_issuance_submissions
            WHERE transaction_hash = ? OR (issue_id = ? AND status = 'pending')
            """,
            (transaction_hash, issue_id),
        ).fetchall()
        if any(tuple(row) != (issue_id, transaction_hash, "pending") for row in submissions):
            raise ValueError("A different or rejected submission is linked to this issuance.")

        now = datetime.now(timezone.utc)
        if issue["status"] != "pending_issuance" or issue["revoked_at"] is not None:
            raise ValueError("Only a pending credential issue can be updated.")
        if issue["lease_status"] != "active" or not (
            datetime.fromisoformat(issue["starts_at"]) <= now < datetime.fromisoformat(issue["ends_at"])
        ):
            raise ValueError("The lease is inactive.")
        if valid_until <= now:
            raise ValueError("The credential has expired.")

        conn.execute(
            """
            INSERT INTO credential_issue_receipts
                (issue_id, transaction_hash, registry_index, registry_subindex, valid_until, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (*receipt, now.isoformat()),
        )
        conn.execute("UPDATE credential_issues SET status = 'issued' WHERE issue_id = ?", (issue_id,))
        conn.execute("""
            UPDATE credential_issuance_submissions
            SET status = 'issued', registration_verified_at = ?
            WHERE transaction_hash = ? AND issue_id = ?
        """, (now.isoformat() if registration_verified else None, transaction_hash, issue_id))
        write_audit_event(
            conn,
            trace_id=f"issuance_{uuid4().hex}",
            actor_type="issuer",
            event_type="residence.issuance_recorded",
            outcome="issued",
            operation_id=issue_id,
        )
        return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue-id", required=True)
    parser.add_argument("--building-id", required=True)
    parser.add_argument("--transaction-hash", required=True)
    parser.add_argument("--registry-index", type=int, required=True)
    parser.add_argument("--registry-subindex", type=int, default=0)
    parser.add_argument("--valid-until", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()

    settings = Settings()
    if settings.zrent_concordium_network != "testnet" or not Path(settings.zrent_db_path).is_file():
        parser.error("An existing ZRent testnet SQLite database is required.")

    try:
        recorded = record_confirmed_testnet_issuance(
            Database(settings.zrent_db_path),
            RoomCatalog(settings.zrent_rooms_path),
            **vars(args),
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps({
        "ok": True,
        "credentialIssueId": args.issue_id,
        "credentialStatus": "issued",
        "recorded": recorded,
    }))


if __name__ == "__main__":
    main()
