"""Reconcile authenticated Residence submissions against the Concordium testnet."""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import sqlite3
from typing import Any

import httpx

from app.business.catalog import RoomCatalog
from app.business.contracts import (
    ClaimResidenceIssuanceBody,
    ResidenceIssuanceClaim,
    ResidenceIssuanceJob,
    ResidenceIssuanceTracking,
    TrackResidenceIssuanceBody,
)
from app.business.service import DomainError
from app.config import Settings
from app.db.database import Database
from app.issuer.record_residence import record_confirmed_testnet_issuance
from app.issuer.residence_registration import TESTNET_SUBMISSION_STATUS, finalized_registration


POLL_INTERVAL = 3
logger = logging.getLogger(__name__)


class ResidenceIssuanceTracker:
    def __init__(self, db: Database, catalog: RoomCatalog, settings: Settings) -> None:
        self.db = db
        self.catalog = catalog
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return self.settings.residence_issuer_tracking_enabled

    def claim(self, body: ClaimResidenceIssuanceBody) -> ResidenceIssuanceClaim:
        registry = self.settings.zrent_residence_registry_index
        if registry is None:
            raise DomainError(503, "issuer_unavailable", "尚未配置居住凭证签发合约。")

        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        with self.db.write_transaction() as conn:
            # Reuse the dispatch on an identical retry, including after a temporary worker interruption.
            previous = conn.execute(
                "SELECT issue_id FROM credential_issuance_dispatches WHERE operation_id = ?",
                (body.operationId,),
            ).fetchone()
            issue = conn.execute(
                """
                SELECT i.issue_id, i.holder_ref, l.room_id
                FROM credential_issues i JOIN occupancies o USING (occupancy_id)
                JOIN leases l USING (lease_id)
                LEFT JOIN credential_issuance_dispatches d USING (issue_id)
                WHERE i.holder_ref = ? AND i.holder_ref = l.holder_ref AND l.property_id = ?
                  AND i.status = 'pending_issuance' AND o.confirmed_at IS NOT NULL AND o.revoked_at IS NULL
                  AND l.status = 'active' AND l.starts_at <= ? AND l.ends_at > ?
                  AND (d.issue_id IS NULL OR d.operation_id = ? OR d.expires_at <= ?)
                  AND NOT EXISTS (SELECT 1 FROM wallet_credential_claims w WHERE w.issue_id=i.issue_id
                                  AND w.holder_key_hash IS NOT NULL)
                  AND (? IS NULL OR i.issue_id = ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM credential_issuance_submissions s
                      WHERE s.issue_id = i.issue_id AND s.status = 'pending'
                  )
                ORDER BY i.created_at, i.issue_id
                LIMIT 1
                """,
                (
                    body.holderRef, self.catalog.community["id"], now_iso, now_iso,
                    body.operationId, now_iso,
                    previous["issue_id"] if previous else None, previous["issue_id"] if previous else None,
                ),
            ).fetchone()
            if issue is None:
                return ResidenceIssuanceClaim(job=None)
            room = self.catalog.get_room(issue["room_id"])
            if room is None:
                raise DomainError(409, "issuance_conflict", "入住楼栋无法匹配房源目录。")
            conn.execute(
                """
                INSERT INTO credential_issuance_dispatches (issue_id, operation_id, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(issue_id) DO UPDATE SET
                    signed_holder_key_hash = CASE WHEN operation_id = excluded.operation_id THEN signed_holder_key_hash END,
                    signed_commitment_digest = CASE WHEN operation_id = excluded.operation_id THEN signed_commitment_digest END,
                    operation_id = excluded.operation_id, expires_at = excluded.expires_at
                """,
                (issue["issue_id"], body.operationId, (now + timedelta(minutes=10)).isoformat()),
            )
        return ResidenceIssuanceClaim(job=ResidenceIssuanceJob(
            credentialIssueId=issue["issue_id"], holderRef=issue["holder_ref"], buildingId=room["buildingId"],
            registryIndex=registry, registrySubindex=self.settings.zrent_residence_registry_subindex,
        ))

    def submit(self, issue_id: str, body: TrackResidenceIssuanceBody) -> ResidenceIssuanceTracking:
        transaction_hash = body.transactionHash.lower()
        holder_key_hash = hashlib.sha256(bytes.fromhex(body.credentialPublicKey)).hexdigest()
        with self.db.write_transaction() as conn:
            issue = conn.execute(
                """
                SELECT i.status, i.holder_ref, l.room_id, r.transaction_hash AS issued_hash
                FROM credential_issues i JOIN occupancies o USING (occupancy_id)
                JOIN leases l USING (lease_id)
                LEFT JOIN credential_issue_receipts r USING (issue_id)
                WHERE i.issue_id = ? AND l.property_id = ? AND o.confirmed_at IS NOT NULL AND o.revoked_at IS NULL
                  AND i.holder_ref = l.holder_ref
                """,
                (issue_id, self.catalog.community["id"]),
            ).fetchone()
            if issue is None or issue["holder_ref"] != body.holderRef:
                raise DomainError(404, "not_found_or_not_owned", "找不到与持有人匹配的待签发记录。")

            existing = conn.execute(
                "SELECT issue_id, holder_key_hash, status FROM credential_issuance_submissions WHERE transaction_hash = ?",
                (transaction_hash,),
            ).fetchone()
            if existing is not None:
                if existing["issue_id"] != issue_id or existing["holder_key_hash"] != holder_key_hash:
                    raise DomainError(409, "issuance_conflict", "该交易已关联其他签发结果。")
                return ResidenceIssuanceTracking(credentialIssueId=issue_id, trackingStatus=existing["status"])
            if issue["status"] == "issued" and issue["issued_hash"] == transaction_hash:
                return ResidenceIssuanceTracking(credentialIssueId=issue_id, trackingStatus="issued")

            dispatch = conn.execute(
                "SELECT operation_id, signed_holder_key_hash FROM credential_issuance_dispatches WHERE issue_id = ?",
                (issue_id,),
            ).fetchone()
            if (dispatch["operation_id"] if dispatch else None) != body.operationId:
                raise DomainError(409, "issuance_conflict", "签发任务已由其他操作领取。")
            if dispatch and dispatch["signed_holder_key_hash"] not in (None, holder_key_hash):
                raise DomainError(409, "issuance_conflict", "钱包登记公钥与本次签名的持有人不匹配。")

            linked = conn.execute(
                """
                SELECT 1 FROM credential_issuance_submissions WHERE issue_id = ? AND status = 'pending'
                UNION ALL
                SELECT 1 FROM credential_issue_receipts WHERE transaction_hash = ?
                """,
                (issue_id, transaction_hash),
            ).fetchone()
            if issue["status"] != "pending_issuance" or linked is not None:
                raise DomainError(409, "issuance_conflict", "已有关联交易或签发结果，请查询原记录。")
            room = self.catalog.get_room(issue["room_id"])
            if room is None:
                raise DomainError(409, "issuance_conflict", "入住楼栋无法匹配房源目录。")

            conn.execute(
                """
                INSERT INTO credential_issuance_submissions
                    (transaction_hash, issue_id, building_id, holder_key_hash,
                     registry_index, registry_subindex, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    transaction_hash, issue_id, room["buildingId"], holder_key_hash,
                    self.settings.zrent_residence_registry_index, self.settings.zrent_residence_registry_subindex,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        return ResidenceIssuanceTracking(credentialIssueId=issue_id, trackingStatus="pending")

    def _claim_pending(self) -> list[sqlite3.Row]:
        now = datetime.now(timezone.utc)
        retry_before = (now - timedelta(seconds=POLL_INTERVAL)).isoformat()
        with self.db.write_transaction() as conn:
            rows = conn.execute(
                """
                SELECT s.* FROM credential_issuance_submissions s JOIN credential_issues i USING (issue_id)
                WHERE s.status = 'pending' AND i.status = 'pending_issuance'
                    AND (checked_at IS NULL OR checked_at <= ?)
                ORDER BY checked_at, created_at, transaction_hash
                LIMIT 8
                """,
                (retry_before,),
            ).fetchall()
            conn.executemany(
                "UPDATE credential_issuance_submissions SET checked_at = ? WHERE transaction_hash = ?",
                [(now.isoformat(), row["transaction_hash"]) for row in rows],
            )
        return rows

    def _apply_final_result(self, row: sqlite3.Row, result: dict[str, Any]) -> None:
        transaction_hash = row["transaction_hash"]
        if result.get("status") != "finalized" or result.get("transactionHash") != transaction_hash:
            return
        if result.get("outcome") not in ("success", "reject"):
            return

        if result["outcome"] == "success":
            trace = result.get("trace")
            if not isinstance(trace, list) or not all(isinstance(update, dict) for update in trace):
                return
            try:
                registration = finalized_registration(
                    result, transaction_hash, row["registry_index"], row["registry_subindex"], row["holder_key_hash"],
                )
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                # An incomplete proxy response is not evidence that another registration is safe.
                return
            if registration is not None:
                try:
                    record_confirmed_testnet_issuance(
                        self.db, self.catalog, issue_id=row["issue_id"], building_id=row["building_id"],
                        transaction_hash=transaction_hash, registry_index=row["registry_index"],
                        registry_subindex=row["registry_subindex"], valid_until=registration[1],
                        registration_verified=True,
                    )
                    return
                except ValueError:
                    # Finalized, but no longer eligible (e.g. expiry or a different binding).
                    pass

        with self.db.write_transaction() as conn:
            conn.execute(
                """UPDATE credential_issuance_submissions SET status = 'rejected'
                WHERE transaction_hash = ? AND status = 'pending'
                  AND issue_id IN (SELECT issue_id FROM credential_issues WHERE status = 'pending_issuance')""",
                (transaction_hash,),
            )

    async def _check_submission(self, client: httpx.AsyncClient, row: sqlite3.Row) -> None:
        try:
            response = await client.get(TESTNET_SUBMISSION_STATUS + row["transaction_hash"])
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError):
            return  # Keep the queued item for the next poll after a temporary lookup failure.
        if isinstance(result, dict):
            await asyncio.to_thread(self._apply_final_result, row, result)

    async def run(self) -> None:
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            while True:
                try:
                    rows = await asyncio.to_thread(self._claim_pending)
                    await asyncio.gather(*(self._check_submission(client, row) for row in rows))
                except sqlite3.Error:
                    logger.exception("Residence issuance reconciliation could not update SQLite.")
                await asyncio.sleep(POLL_INTERVAL)
