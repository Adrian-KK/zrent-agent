"""Create and reconcile one-off Concordium Testnet rent payments."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import logging
import sqlite3
from uuid import uuid4

import httpx
from pydantic import TypeAdapter, ValidationError

from app.audit.logger import write_audit_event
from app.business.contracts import BusinessStatus, ProofStatus, RequestAction
from app.business.service import CallerContext, DomainError, ZRentService
from app.issuer.track_residence import POLL_INTERVAL, TESTNET_SUBMISSION_STATUS
from app.payments.contracts import AccountAddress, CreatePaymentBody, Payment, PaymentList, ReportTransactionBody


MICRO_CCD_PER_CCD = 1_000_000
EXPLORER_TRANSACTION = "https://ccdexplorer.io/testnet/transaction/"
DEMO_PAYMENT_LEASE_STATUS = "payment_demo"
logger = logging.getLogger(__name__)


def _memo(payment_id: str) -> str:
    # The public memo contains no lease, request, or renter identifiers.
    return "zrent-" + sha256(payment_id.encode("ascii")).hexdigest()


def _payment(row: sqlite3.Row) -> Payment:
    tx_hash = row["transaction_hash"]
    amount = Decimal(row["amount_micro_ccd"]) / MICRO_CCD_PER_CCD
    return Payment(
        paymentId=row["payment_id"],
        roomId=row["room_id"],
        leaseId=row["lease_id"],
        requestId=row["request_id"],
        billingMonth=row["billing_month"],
        amountCcd=str(amount),
        amountMicroCcd=row["amount_micro_ccd"],
        recipient=row["recipient"],
        memo=_memo(row["payment_id"]),
        status=row["status"],
        transactionHash=tx_hash,
        explorerUrl=EXPLORER_TRANSACTION + tx_hash if tx_hash else None,
        failureCode=row["failure_code"],
        createdAt=row["created_at"],
        confirmedAt=row["confirmed_at"],
    )


def _audit(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    event: str,
    outcome: str,
    caller: CallerContext | None = None,
    *,
    error_code: str | None = None,
) -> None:
    metadata = {"roomId": row["room_id"]}
    if error_code:
        metadata["errorCode"] = error_code
    write_audit_event(
        conn,
        trace_id=caller.trace_id if caller and caller.trace_id else f"trc_{uuid4().hex[:12]}",
        actor_type=caller.actor_type if caller else "system",
        event_type=f"payment.{event}",
        outcome=outcome,
        request_id=row["request_id"],
        operation_id=row["payment_id"],
        metadata=metadata,
    )


class PaymentService:
    def __init__(self, business: ZRentService) -> None:
        self.business = business
        self.db = business.db
        self.settings = business.settings

    @property
    def enabled(self) -> bool:
        return self.settings.zrent_enable_payments and self.settings.zrent_concordium_network == "testnet"

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise DomainError(404, "payments_disabled", "当前未启用测试网付款。")

    @staticmethod
    def _owned_lease(conn: sqlite3.Connection, caller: CallerContext, lease_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM leases WHERE lease_id = ? AND user_id = ?", (lease_id, caller.user_id)
        ).fetchone()
        if row is None:
            raise DomainError(404, "not_found_or_not_owned", "租约不存在或无权访问。")
        return row

    @staticmethod
    def _owned_payment(conn: sqlite3.Connection, caller: CallerContext, payment_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM payments WHERE payment_id = ? AND user_id = ?", (payment_id, caller.user_id)
        ).fetchone()
        if row is None:
            raise DomainError(404, "not_found_or_not_owned", "付款记录不存在或无权访问。")
        return row

    @staticmethod
    def _lease_is_active(lease: sqlite3.Row, now: datetime) -> bool:
        return lease["status"] == "active" and (
            datetime.fromisoformat(lease["starts_at"]) <= now < datetime.fromisoformat(lease["ends_at"])
        )

    def _resolve_precheck_lease(
        self, conn: sqlite3.Connection, caller: CallerContext, room_id: str, now: datetime,
    ) -> sqlite3.Row:
        property_id = self.business.catalog.community["id"]
        leases = conn.execute(
            "SELECT * FROM leases WHERE user_id = ? AND property_id = ? AND room_id = ?",
            (caller.user_id, property_id, room_id),
        ).fetchall()
        property_leases = [lease for lease in leases if lease["status"] != DEMO_PAYMENT_LEASE_STATUS]
        if property_leases:
            active = [lease for lease in property_leases if self._lease_is_active(lease, now)]
            if not active:
                raise DomainError(409, "lease_not_active", "租约未生效或已失效。")
            if len(active) > 1:
                raise DomainError(409, "lease_id_required", "该房源有多份有效租约，请指定租约。")
            return active[0]
        if leases:
            return leases[0]

        # Share the monthly payment limit across repeated pre-checks for the same renter and room.
        lease_id = f"lease-payment-demo-{uuid4().hex}"
        lease = conn.execute(
            """INSERT INTO leases (lease_id, property_id, user_id, room_id, holder_ref, status, starts_at, ends_at)
               VALUES (?, ?, ?, ?, ?, 'active', ?, ?) RETURNING *""",
            (lease_id, property_id, caller.user_id, room_id, lease_id,
             now.isoformat(), (now + timedelta(days=365)).isoformat()),
        ).fetchone()
        conn.execute(
            "INSERT INTO occupancies (occupancy_id, lease_id) VALUES (?, ?)",
            (lease_id.replace("lease-", "occ-", 1), lease_id),
        )
        return lease

    def create(self, caller: CallerContext, body: CreatePaymentBody, key: str) -> tuple[int, Payment]:
        self._require_enabled()
        self.business.check_agent_badge(caller)
        with self.db.write_transaction() as conn:
            lease = self._owned_lease(conn, caller, body.leaseId) if body.leaseId is not None else None
            prior = conn.execute(
                "SELECT * FROM payments WHERE user_id = ? AND idempotency_key = ?", (caller.user_id, key)
            ).fetchone()
            if prior is not None:
                if (prior["room_id"], prior["request_id"]) != (body.roomId, body.requestId) or (
                    body.leaseId is not None and prior["lease_id"] != body.leaseId
                ):
                    raise DomainError(409, "idempotency_conflict", "该幂等键已用于其他付款意向。")
                self._check_quote(body, prior["amount_micro_ccd"], prior["recipient"], replay=True)
                return 200, _payment(prior)

            room = self.business.catalog.get_room(body.roomId)
            if room is None or (lease is not None and (
                lease["room_id"] != body.roomId or lease["property_id"] != self.business.catalog.community["id"]
            )):
                raise DomainError(422, "payment_target_mismatch", "租约和房源不匹配。")
            request = conn.execute(
                """SELECT target_json, proof_status, business_status FROM requests
                   WHERE request_id = ? AND user_id = ? AND action = ?""",
                (body.requestId, caller.user_id, RequestAction.income_precheck.value),
            ).fetchone()
            if request is None:
                raise DomainError(404, "not_found_or_not_owned", "收入预检申请不存在或无权访问。")
            if json.loads(request["target_json"]).get("roomId") != body.roomId:
                raise DomainError(422, "payment_target_mismatch", "收入预检申请和房源不匹配。")
            if (request["proof_status"], request["business_status"]) != (
                ProofStatus.verified.value, BusinessStatus.completed.value
            ):
                raise DomainError(409, "income_precheck_required", "付款前须先通过收入预检。")

            now = datetime.now(timezone.utc)
            if lease is None:
                lease = self._resolve_precheck_lease(conn, caller, body.roomId, now)
            elif lease["status"] != DEMO_PAYMENT_LEASE_STATUS and not self._lease_is_active(lease, now):
                raise DomainError(409, "lease_not_active", "租约未生效或已失效。")
            lease_id = lease["lease_id"]
            billing_month = now.strftime("%Y-%m")
            if conn.execute(
                """SELECT 1 FROM payments WHERE lease_id = ? AND billing_month = ?
                   AND status IN ('pending', 'confirmed')""",
                (lease_id, billing_month),
            ).fetchone() is not None:
                raise DomainError(409, "payment_already_exists", "该租约本月已有待处理或已确认的付款。")

            # USD 1,000 per CCD in the simulation, expressed exactly in micro-CCD.
            scaled_amount = Decimal(str(room["monthlyRent"])) * 1000
            if not 0 < scaled_amount < 2**63 or scaled_amount != scaled_amount.to_integral_value():
                raise DomainError(503, "payment_unavailable", "房源租金无法换算为有效的测试网付款金额。")
            amount = int(scaled_amount)
            try:
                recipient = TypeAdapter(AccountAddress).validate_python(self.settings.zrent_payment_recipient)
            except ValidationError:
                raise DomainError(503, "payment_unavailable", "测试网收款账户配置无效。") from None
            self._check_quote(body, amount, recipient)
            payment_id = f"pay_{uuid4().hex}"
            row = conn.execute(
                """INSERT INTO payments (
                       payment_id, lease_id, request_id, user_id, room_id, billing_month,
                       idempotency_key, amount_micro_ccd, recipient, status, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?) RETURNING *""",
                (payment_id, lease_id, body.requestId, caller.user_id, body.roomId, billing_month,
                 key, amount, recipient, now.isoformat()),
            ).fetchone()
            _audit(conn, row, "created", "pending", caller)
            return 201, _payment(row)

    @staticmethod
    def _check_quote(body: CreatePaymentBody, amount: int, recipient: str, *, replay: bool = False) -> None:
        if (body.amountCcd is not None and body.amountCcd != Decimal(amount) / MICRO_CCD_PER_CCD) or (
            body.recipient is not None and body.recipient != recipient
        ):
            code = "idempotency_conflict" if replay else "payment_quote_mismatch"
            raise DomainError(409, code, "付款金额或收款账户与服务端报价不匹配。")

    def get(self, caller: CallerContext, payment_id: str) -> Payment:
        self._require_enabled()
        with self.db.read() as conn:
            return _payment(self._owned_payment(conn, caller, payment_id))

    def list_for_lease(self, caller: CallerContext, lease_id: str) -> PaymentList:
        self._require_enabled()
        with self.db.read() as conn:
            self._owned_lease(conn, caller, lease_id)
            rows = conn.execute(
                """SELECT * FROM payments WHERE lease_id = ? AND user_id = ?
                   ORDER BY created_at DESC, payment_id DESC""",
                (lease_id, caller.user_id),
            )
            return PaymentList(items=[_payment(row) for row in rows])

    def _require_renter(self, caller: CallerContext) -> None:
        self._require_enabled()
        if caller.actor_type != "renter":
            raise DomainError(403, "permission_denied", "付款的钱包操作需要租客本人。")

    def report(self, caller: CallerContext, payment_id: str, body: ReportTransactionBody) -> Payment:
        self._require_renter(caller)
        tx_hash = body.transactionHash.lower()
        with self.db.write_transaction() as conn:
            row = self._owned_payment(conn, caller, payment_id)
            if row["transaction_hash"] == tx_hash and row["payer_address"] == body.payerAddress:
                return _payment(row)
            if row["status"] != "pending" or row["transaction_hash"] is not None:
                raise DomainError(409, "payment_conflict", "付款已关联交易或已结束，请查询原付款记录。")
            if conn.execute(
                "SELECT 1 FROM payments WHERE transaction_hash = ? AND status = 'confirmed'", (tx_hash,)
            ).fetchone() is not None:
                raise DomainError(409, "transaction_already_used", "该交易已关联已确认付款。")
            row = conn.execute(
                "UPDATE payments SET transaction_hash = ?, payer_address = ? WHERE payment_id = ? RETURNING *",
                (tx_hash, body.payerAddress, payment_id),
            ).fetchone()
            _audit(conn, row, "transaction_reported", "pending", caller)
            return _payment(row)

    def cancel(self, caller: CallerContext, payment_id: str) -> Payment:
        self._require_renter(caller)
        with self.db.write_transaction() as conn:
            row = self._owned_payment(conn, caller, payment_id)
            if row["status"] == "cancelled":
                return _payment(row)
            if row["status"] != "pending" or row["transaction_hash"] is not None:
                raise DomainError(409, "payment_conflict", "只有尚未提交交易的付款意向可以取消。")
            row = conn.execute(
                """UPDATE payments SET status = 'cancelled', failure_code = 'wallet_cancelled'
                   WHERE payment_id = ? RETURNING *""",
                (payment_id,),
            ).fetchone()
            _audit(conn, row, "cancelled", "cancelled", caller, error_code="wallet_cancelled")
            return _payment(row)

    def _pending(self, after_id: str) -> list[sqlite3.Row]:
        with self.db.read() as conn:
            return conn.execute(
                """SELECT * FROM payments WHERE status = 'pending' AND transaction_hash IS NOT NULL
                   AND payment_id > ? ORDER BY payment_id LIMIT 8""",
                (after_id,),
            ).fetchall()

    def _apply_result(self, row: sqlite3.Row, result: dict) -> None:
        tx_hash = row["transaction_hash"]
        if result.get("status") != "finalized" or result.get("transactionHash") != tx_hash:
            return
        outcome = result.get("outcome")
        if outcome not in ("success", "reject"):
            return
        if outcome == "reject":
            error = "transaction_rejected"
        else:
            memo = _memo(row["payment_id"]).encode("ascii")
            # A CBOR text string of 24–255 bytes has a 0x78 tag and one length byte.
            memo_hex = (bytes((0x78, len(memo))) + memo).hex()
            returned_memo = result.get("memo")
            chain_amount = result.get("amount")
            matches = (
                result.get("sender") == row["payer_address"]
                and result.get("to") == row["recipient"]
                and type(chain_amount) in (str, int)
                and str(chain_amount) == str(row["amount_micro_ccd"])
                and isinstance(returned_memo, str)
                and returned_memo.lower() == memo_hex
            )
            error = None if matches else "transaction_mismatch"

        with self.db.write_transaction() as conn:
            if error is None and conn.execute(
                """SELECT 1 FROM payments WHERE transaction_hash = ? AND status = 'confirmed'
                   AND payment_id != ?""",
                (tx_hash, row["payment_id"]),
            ).fetchone() is not None:
                error = "transaction_already_used"
            status = "failed" if error else "confirmed"
            changed = conn.execute(
                """UPDATE payments SET status = ?, failure_code = ?, confirmed_at = ?
                   WHERE payment_id = ? AND transaction_hash = ? AND status = 'pending' RETURNING *""",
                (status, error, None if error else datetime.now(timezone.utc).isoformat(), row["payment_id"], tx_hash),
            ).fetchone()
            if changed is not None:
                _audit(conn, changed, status, status, error_code=error)

    async def _check_submission(self, client: httpx.AsyncClient, row: sqlite3.Row) -> None:
        try:
            response = await client.get(TESTNET_SUBMISSION_STATUS + row["transaction_hash"])
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError):
            return
        if isinstance(result, dict):
            await asyncio.to_thread(self._apply_result, row, result)

    async def run(self) -> None:
        after_id = ""
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            while True:
                try:
                    rows = await asyncio.to_thread(self._pending, after_id)
                    after_id = rows[-1]["payment_id"] if len(rows) == 8 else ""
                    await asyncio.gather(*(self._check_submission(client, row) for row in rows))
                except sqlite3.Error:
                    logger.exception("Payment reconciliation could not update SQLite.")
                await asyncio.sleep(POLL_INTERVAL)
