"""Core ZRent S1 business service: transactional requests, idempotency, consent, ZK verification & conversations."""
import base64
import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from app.audit.logger import write_audit_event
from app.business.catalog import RoomCatalog
from app.business.contracts import (
    BusinessStatus,
    CalendarSyncStatus,
    CardRef,
    NextAction,
    OccupancyConfirmation,
    ProofStatus,
    RequestAction,
    RequestEnvelope,
    ResidencyStatus,
    WaitReason,
)
from app.config import Settings
from app.db.database import Database
from app.trust.badge import AgentBadgeGate, BadgeCheckError
from app.zk.verifier import (
    BusinessVerificationError,
    CryptoVerificationRejectedError,
    CryptoVerifierClient,
    VerifierUnavailableError,
    build_income_policy,
    verify_business_layer,
)


class DomainError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        next_action: NextAction = NextAction.none,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.next_action = next_action


@dataclass(frozen=True)
class CallerContext:
    actor_type: str  # "renter" | "agent"
    user_id: str
    principal: str
    agent_profile_id: str
    conversation_id: str | None = None
    runtime_session_id: str | None = None
    trace_id: str = ""


@dataclass(frozen=True)
class PropertyCaller:
    property_id: str
    trace_id: str


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _check_proof_request_expiry(business_status: str, proof_expires_at: str, now_dt: datetime) -> None:
    if business_status == BusinessStatus.expired.value or _parse_iso(proof_expires_at) <= now_dt:
        raise DomainError(
            410,
            "request_expired",
            "单次挑战已过期，请重新发起申请并确认。",
            next_action=NextAction.start_new_request,
        )


class ZRentService:
    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        catalog: RoomCatalog,
        verifier: CryptoVerifierClient,
        badge_gate: AgentBadgeGate,
    ) -> None:
        self.settings = settings
        self.db = db
        self.catalog = catalog
        self.verifier = verifier
        self.badge_gate = badge_gate

    # ---------- Conversation Binding & Runs ----------

    def create_conversation(
        self,
        *,
        user_id: str,
        runtime_session_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        conversation_id = conversation_id or self.new_conversation_id()
        rt_session = runtime_session_id or f"rts_{uuid.uuid4().hex[:16]}"
        now = _utc_now().isoformat()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO conversations (
                    conversation_id, user_id, runtime_session_id, agent_profile_id, status, created_at
                ) VALUES (?, ?, ?, ?, 'active', ?)
                """,
                (
                    conversation_id,
                    user_id,
                    rt_session,
                    self.settings.zrent_default_agent_profile_id,
                    now,
                ),
            )
        return {
            "ok": True,
            "conversationId": conversation_id,
            "runtimeSessionId": rt_session,
            "agentProfileId": self.settings.zrent_default_agent_profile_id,
            "status": "active",
            "createdAt": now,
        }

    @staticmethod
    def new_conversation_id() -> str:
        return f"conv_{uuid.uuid4().hex[:16]}"

    def resolve_runtime_session(self, runtime_session_id: str) -> dict[str, Any] | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE runtime_session_id = ? AND status = 'active'",
                (runtime_session_id,),
            ).fetchone()
            return dict(row) if row else None

    def conversation_runtime_session(self, caller: CallerContext, conversation_id: str) -> str:
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT runtime_session_id FROM conversations
                WHERE conversation_id = ? AND user_id = ? AND status = 'active'
                """,
                (conversation_id, caller.user_id),
            ).fetchone()
            if row is None:
                raise DomainError(404, "not_found_or_not_owned", "会话不存在或无权访问。")
            return row["runtime_session_id"]

    def bind_runtime_session(self, caller: CallerContext, conversation_id: str, session_id: str) -> None:
        with self.db.write_transaction() as conn:
            update = conn.execute(
                """
                UPDATE conversations SET runtime_session_id = ?
                WHERE conversation_id = ? AND user_id = ? AND status = 'active'
                """,
                (session_id, conversation_id, caller.user_id),
            )
            if update.rowcount != 1:
                raise DomainError(404, "not_found_or_not_owned", "会话不存在或无权访问。")

    def create_run(
        self,
        *,
        caller: CallerContext,
        conversation_id: str,
        client_message_id: str,
        text: str,
    ) -> tuple[int, dict[str, Any]]:
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        now = _utc_now().isoformat()
        with self.db.write_transaction() as conn:
            conv = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if not conv or conv["user_id"] != caller.user_id or conv["status"] != "active":
                raise DomainError(404, "not_found_or_not_owned", "会话不存在或无权访问。")

            existing = conn.execute(
                """
                SELECT * FROM conversation_runs
                WHERE conversation_id = ? AND client_message_id = ?
                """,
                (conversation_id, client_message_id),
            ).fetchone()
            if existing:
                if existing["text_hash"] != text_hash:
                    raise DomainError(
                        409,
                        "idempotency_conflict",
                        "相同 clientMessageId 不能用于不同消息内容。",
                        next_action=NextAction.refresh_request,
                    )
                status_code = 202 if existing["status"] == "running" else 200
                return status_code, self._format_run(existing)

            active = conn.execute(
                """
                SELECT run_id FROM conversation_runs
                WHERE conversation_id = ? AND status = 'running'
                """,
                (conversation_id,),
            ).fetchone()
            if active:
                raise DomainError(
                    409,
                    "run_in_progress",
                    "当前会话已有进行中的轮次，请等待完成后再发新消息。",
                    retryable=True,
                    next_action=NextAction.refresh_request,
                )

            run_id = f"run_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO conversation_runs (
                    run_id, conversation_id, user_id, client_message_id, text_hash,
                    status, wait_reason, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'running', 'none', NULL, ?, ?)
                """,
                (run_id, conversation_id, caller.user_id, client_message_id, text_hash, now, now),
            )
            row = conn.execute(
                "SELECT * FROM conversation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return 201, self._format_run(row)

    def complete_run(
        self,
        *,
        run_id: str,
        status: str,
        wait_reason: WaitReason = WaitReason.none,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now().isoformat()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE conversation_runs
                SET status = ?, wait_reason = ?, result_json = ?, error_code = ?, updated_at = ?
                WHERE run_id = ? AND status = 'running'
                """,
                (
                    status,
                    wait_reason.value,
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                    error_code,
                    now,
                    run_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM conversation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return self._format_run(row)

    def get_run(self, *, caller: CallerContext, conversation_id: str, run_id: str) -> dict[str, Any]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM conversation_runs WHERE conversation_id = ? AND run_id = ?",
                (conversation_id, run_id),
            ).fetchone()
            if not row or row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "对话轮次不存在或无权访问。")
            return self._format_run(row)

    def cancel_run(self, *, caller: CallerContext, conversation_id: str, run_id: str) -> dict[str, Any]:
        now = _utc_now().isoformat()
        with self.db.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM conversation_runs WHERE conversation_id = ? AND run_id = ?",
                (conversation_id, run_id),
            ).fetchone()
            if not row or row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "对话轮次不存在或无权访问。")
            if row["status"] == "running":
                conn.execute(
                    "UPDATE conversation_runs SET status = 'cancelled', updated_at = ? WHERE run_id = ?",
                    (now, run_id),
                )
            updated = conn.execute(
                "SELECT * FROM conversation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return self._format_run(updated)

    def _format_run(self, row: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "runId": row["run_id"],
            "conversationId": row["conversation_id"],
            "statusUrl": f"/api/conversations/{row['conversation_id']}/runs/{row['run_id']}",
            "status": row["status"],
            "waitReason": row["wait_reason"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "errorCode": row["error_code"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    # ---------- Request Draft Creation (Transactional Idempotency) ----------

    def create_request(
        self,
        *,
        caller: CallerContext,
        action: RequestAction,
        target: dict[str, Any],
        operation_id: str,
    ) -> tuple[int, RequestEnvelope]:
        # Feature flag gate (Decision 8A)
        if action in (
            RequestAction.facility_booking,
            RequestAction.facility_cancel,
            RequestAction.facility_reschedule,
        ) and not self.settings.zrent_enable_facilities:
            raise DomainError(
                422,
                "unsupported_action",
                "社区设施预约功能当前未启用（ZRENT_ENABLE_FACILITIES=false）。",
                next_action=NextAction.none,
            )

        if action != RequestAction.income_precheck:
            raise DomainError(
                422,
                "unsupported_action",
                f"当前 S1 阶段暂未开放动作 {action.value}。",
                next_action=NextAction.none,
            )

        # Mandatory backend Agent Badge gate on agent write calls
        if caller.actor_type == "agent":
            try:
                self.badge_gate.verify_agent(caller.agent_profile_id)
            except BadgeCheckError as exc:
                raise DomainError(
                    exc.status_code,
                    exc.code,
                    exc.message,
                    retryable=exc.retryable,
                    next_action=NextAction.wait_service if exc.retryable else NextAction.none,
                ) from exc

        room_id = target.get("roomId")
        if not isinstance(room_id, str) or not room_id.strip():
            raise DomainError(422, "invalid_input", "income_precheck 必须提供有效的 roomId。")
        extra_keys = set(target.keys()) - {"roomId"}
        if extra_keys:
            raise DomainError(422, "invalid_input", f"包含未声明的 target 字段: {sorted(extra_keys)}")

        room = self.catalog.get_room(room_id)
        if not room:
            raise DomainError(404, "not_found_or_not_owned", f"房源 {room_id} 不在正式目录中。")

        canonical_payload = {"action": action.value, "target": {"roomId": room_id}}
        payload_hash = _canonical_hash(canonical_payload)
        now_dt = _utc_now()
        now = now_dt.isoformat()
        expires_at = (now_dt + timedelta(seconds=self.settings.zrent_request_ttl_seconds)).isoformat()

        registry_index, credential_type, statement = build_income_policy(
            room["minimumMonthlyIncome"],
            registry_index=self.settings.zrent_income_registry_index,
        )
        policy_snapshot = {
            "ruleVersion": room["ruleVersion"],
            "scope": "income_precheck",
            "roomId": room["roomId"],
            "roomName": room["name"],
            "monthlyRent": room["monthlyRent"],
            "minimumMonthlyIncome": room["minimumMonthlyIncome"],
            "currency": room["currency"],
            "registryIndex": registry_index,
            "credentialType": credential_type,
            "statement": statement,
            "network": self.settings.zrent_concordium_network,
        }

        with self.db.write_transaction() as conn:
            # 1. Check idempotency record first (Phase 03 §6.1)
            existing_op = conn.execute(
                """
                SELECT * FROM operations
                WHERE principal = ? AND action = ? AND operation_id = ?
                """,
                (caller.principal, action.value, operation_id),
            ).fetchone()
            if existing_op:
                if existing_op["payload_hash"] != payload_hash:
                    raise DomainError(
                        409,
                        "idempotency_conflict",
                        "相同的 Idempotency-Key 不能用于不同的业务参数。",
                        next_action=NextAction.refresh_request,
                    )
                req_row = conn.execute(
                    "SELECT * FROM requests WHERE request_id = ?",
                    (existing_op["resource_id"],),
                ).fetchone()
                return 200, self._to_request_envelope(req_row)

            # 2. Anti-probing guard: limit distinct room thresholds probed per renter per hour
            one_hour_ago = (now_dt - timedelta(hours=1)).isoformat()
            recent_rooms = conn.execute(
                """
                SELECT DISTINCT json_extract(target_json, '$.roomId') AS rid
                FROM requests
                WHERE user_id = ? AND action = 'income_precheck' AND created_at >= ?
                """,
                (caller.user_id, one_hour_ago),
            ).fetchall()
            recent_set = {r["rid"] for r in recent_rooms if r["rid"]}
            if room_id not in recent_set and len(recent_set) >= self.settings.zrent_probing_max_distinct_rooms_per_hour:
                raise DomainError(
                    429,
                    "rate_limited",
                    "短时间内切换过多房源门槛，为保护隐私已触发限流，请稍后再试。",
                    retryable=True,
                    next_action=NextAction.wait_service,
                )

            request_id = f"req_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO requests (
                    request_id, user_id, conversation_id, agent_profile_id, action,
                    target_json, policy_snapshot_json, version,
                    proof_status, business_status, calendar_sync_status, wait_reason, next_action,
                    receipt_json, expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    request_id,
                    caller.user_id,
                    caller.conversation_id,
                    caller.agent_profile_id,
                    action.value,
                    json.dumps({"roomId": room_id}, ensure_ascii=False),
                    json.dumps(policy_snapshot, ensure_ascii=False),
                    ProofStatus.not_started.value,
                    BusinessStatus.awaiting_confirmation.value,
                    CalendarSyncStatus.not_applicable.value,
                    WaitReason.waiting_user.value,
                    NextAction.open_confirm_card.value,
                    expires_at,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO operations (
                    principal, action, operation_id, payload_hash,
                    resource_kind, resource_id, status, created_at
                ) VALUES (?, ?, ?, ?, 'request', ?, 'committed', ?)
                """,
                (caller.principal, action.value, operation_id, payload_hash, request_id, now),
            )
            write_audit_event(
                conn,
                trace_id=caller.trace_id or uuid.uuid4().hex[:12],
                actor_type=caller.actor_type,
                event_type="request.draft_created",
                outcome="ok",
                request_id=request_id,
                operation_id=operation_id,
                rule_version=room["ruleVersion"],
                metadata={
                    "roomId": room_id,
                    "action": action.value,
                    "version": 1,
                    "proofStatus": ProofStatus.not_started.value,
                    "businessStatus": BusinessStatus.awaiting_confirmation.value,
                    "waitReason": WaitReason.waiting_user.value,
                    "nextAction": NextAction.open_confirm_card.value,
                    "agentProfileId": caller.agent_profile_id,
                    "conversationId": caller.conversation_id,
                },
            )
            req_row = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            return 201, self._to_request_envelope(req_row)

    # ---------- Consent & Challenge Creation (Renter Only) ----------

    def record_consent(
        self,
        *,
        caller: CallerContext,
        request_id: str,
        expected_version: int,
        confirmed_content_version: int | None,
        operation_id: str,
    ) -> tuple[int, RequestEnvelope]:
        if caller.actor_type != "renter":
            raise DomainError(
                403,
                "permission_denied",
                "业务确认只能来自已认证租客页面，Agent 运行时禁止代签 Consent。",
                next_action=NextAction.open_confirm_card,
            )

        now_dt = _utc_now()
        now = now_dt.isoformat()
        payload_hash = _canonical_hash(
            {
                "requestId": request_id,
                "expectedVersion": expected_version,
                "confirmedContentVersion": confirmed_content_version,
            }
        )

        with self.db.write_transaction() as conn:
            # Check idempotency before version check (Phase 03 §6.1)
            existing_op = conn.execute(
                """
                SELECT * FROM operations
                WHERE principal = ? AND action = 'consent' AND operation_id = ?
                """,
                (caller.principal, operation_id),
            ).fetchone()
            if existing_op:
                if existing_op["payload_hash"] != payload_hash:
                    raise DomainError(
                        409,
                        "idempotency_conflict",
                        "相同的 Idempotency-Key 不能用于不同的确认参数。",
                        next_action=NextAction.refresh_request,
                    )
                req_row = conn.execute(
                    "SELECT * FROM requests WHERE request_id = ?", (request_id,)
                ).fetchone()
                if not req_row or req_row["user_id"] != caller.user_id:
                    raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")
                return 200, self._to_request_envelope(req_row)

            req_row = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not req_row or req_row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")

            if _parse_iso(req_row["expires_at"]) <= now_dt:
                self._mark_expired_in_tx(conn, req_row, now)
                raise DomainError(
                    410,
                    "request_expired",
                    "该申请草稿已过期，请重新创建草稿并确认。",
                    next_action=NextAction.start_new_request,
                )

            if req_row["version"] != expected_version:
                raise DomainError(
                    409,
                    "stale_version",
                    "申请版本已变化，请先刷新最新状态后再确认。",
                    next_action=NextAction.refresh_request,
                )

            if req_row["business_status"] != BusinessStatus.awaiting_confirmation.value:
                raise DomainError(
                    409,
                    "stale_version",
                    f"当前申请状态为 {req_row['business_status']}，不可重复确认。",
                    next_action=NextAction.refresh_request,
                )

            policy = json.loads(req_row["policy_snapshot_json"])
            challenge = secrets.token_hex(32)
            challenge_expires_dt = min(
                now_dt + timedelta(seconds=self.settings.zrent_challenge_ttl_seconds),
                _parse_iso(req_row["expires_at"]),
            )
            challenge_expires_at = challenge_expires_dt.isoformat()
            consent_id = f"cns_{uuid.uuid4().hex[:16]}"
            proof_req_id = f"prf_{uuid.uuid4().hex[:16]}"
            new_version = req_row["version"] + 1

            conn.execute(
                """
                INSERT INTO consents (
                    consent_id, request_id, user_id, purpose,
                    target_version, content_version, confirmed_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    consent_id,
                    request_id,
                    caller.user_id,
                    req_row["action"],
                    expected_version,
                    confirmed_content_version,
                    now,
                    challenge_expires_at,
                ),
            )
            conn.execute(
                """
                INSERT INTO proof_requests (
                    proof_request_id, request_id, challenge, registry_index,
                    credential_type, statement_json, network,
                    expires_at, consumed_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    proof_req_id,
                    request_id,
                    challenge,
                    policy["registryIndex"],
                    policy["credentialType"],
                    json.dumps(policy["statement"], ensure_ascii=False),
                    policy["network"],
                    challenge_expires_at,
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE requests
                SET version = ?, proof_status = ?, business_status = ?,
                    wait_reason = ?, next_action = ?, updated_at = ?
                WHERE request_id = ?
                """,
                (
                    new_version,
                    ProofStatus.awaiting_proof.value,
                    BusinessStatus.awaiting_proof.value,
                    WaitReason.waiting_wallet.value,
                    NextAction.open_wallet.value,
                    now,
                    request_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO operations (
                    principal, action, operation_id, payload_hash,
                    resource_kind, resource_id, status, created_at
                ) VALUES (?, 'consent', ?, ?, 'request', ?, 'committed', ?)
                """,
                (caller.principal, operation_id, payload_hash, request_id, now),
            )
            write_audit_event(
                conn,
                trace_id=caller.trace_id or uuid.uuid4().hex[:12],
                actor_type="renter",
                event_type="request.consent_recorded",
                outcome="ok",
                request_id=request_id,
                operation_id=operation_id,
                rule_version=policy.get("ruleVersion"),
                metadata={
                    "roomId": policy.get("roomId"),
                    "version": new_version,
                    "proofStatus": ProofStatus.awaiting_proof.value,
                    "businessStatus": BusinessStatus.awaiting_proof.value,
                    "waitReason": WaitReason.waiting_wallet.value,
                    "nextAction": NextAction.open_wallet.value,
                },
            )
            updated = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            return 200, self._to_request_envelope(updated)

    # ---------- Read-only Proof Request (Renter Only, Never Regenerates) ----------

    def get_proof_request(self, *, caller: CallerContext, request_id: str) -> dict[str, Any]:
        if caller.actor_type != "renter":
            raise DomainError(
                403,
                "permission_denied",
                "挑战与证明条件只能由已认证前端页面直接读取，禁止返回模型。",
                next_action=NextAction.open_wallet,
            )

        now_dt = _utc_now()
        with self.db.read() as conn:
            req_row = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not req_row or req_row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")

            if req_row["proof_status"] == ProofStatus.not_required.value:
                raise DomainError(
                    422,
                    "proof_not_required",
                    "该申请无需钱包出证。",
                    next_action=NextAction.none,
                )

            pr = conn.execute(
                "SELECT * FROM proof_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not pr:
                raise DomainError(
                    409,
                    "consent_required",
                    "请先在确认卡完成用途确认后再读取证明挑战。",
                    next_action=NextAction.open_confirm_card,
                )
            if pr["consumed_at"] is not None:
                raise DomainError(
                    409,
                    "challenge_already_consumed",
                    "该次挑战已消费，不能重复使用。",
                    next_action=NextAction.refresh_request,
                )
            _check_proof_request_expiry(req_row["business_status"], pr["expires_at"], now_dt)

            return {
                "ok": True,
                "requestId": request_id,
                "proofRequestId": pr["proof_request_id"],
                "challenge": pr["challenge"],
                "registryIndex": pr["registry_index"],
                "credentialType": pr["credential_type"],
                "network": pr["network"],
                "statement": json.loads(pr["statement_json"]),
                "expiresAt": pr["expires_at"],
            }

    # ---------- Two-Layer Presentation Verification (Renter Direct Bypass Only) ----------

    def submit_presentation(
        self,
        *,
        caller: CallerContext,
        request_id: str,
        outcome: str,
        presentation: dict[str, Any] | None,
    ) -> RequestEnvelope:
        if caller.actor_type != "renter":
            raise DomainError(
                403,
                "permission_denied",
                "原始 ZK 证明只能由前端直交验证后端，严禁经由 Agent 或模型中转。",
                next_action=NextAction.open_wallet,
            )

        now_dt = _utc_now()
        now = now_dt.isoformat()

        # Non-presentation wallet outcomes (proof_not_obtained / user_cancelled)
        if outcome in ("proof_not_obtained", "user_cancelled"):
            return self._record_wallet_non_proof_outcome(
                caller=caller, request_id=request_id, outcome=outcome, now_dt=now_dt
            )

        # Step 1 (Short TX): Claim single verification attempt lease & read challenge outside external HTTP call
        attempt_id = f"att_{uuid.uuid4().hex[:16]}"
        lease_until = (now_dt + timedelta(seconds=30)).isoformat()
        with self.db.write_transaction() as conn:
            req_row = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not req_row or req_row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")

            pr = conn.execute(
                "SELECT * FROM proof_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not pr:
                raise DomainError(
                    409,
                    "consent_required",
                    "请先完成用途确认后再提交证明。",
                    next_action=NextAction.open_confirm_card,
                )
            if pr["consumed_at"] is not None:
                raise DomainError(
                    409,
                    "challenge_already_consumed",
                    "该次挑战已被消费，拒绝重放提交。",
                    next_action=NextAction.refresh_request,
                )
            _check_proof_request_expiry(req_row["business_status"], pr["expires_at"], now_dt)

            if pr["attempt_lease_until"] and _parse_iso(pr["attempt_lease_until"]) > now_dt:
                raise DomainError(
                    409,
                    "verification_in_progress",
                    "当前申请正在核验中，请勿重复提交。",
                    retryable=True,
                    next_action=NextAction.refresh_request,
                )

            expected_challenge = pr["challenge"]
            if presentation is None or presentation.get("presentationContext") != expected_challenge:
                raise DomainError(
                    422,
                    "invalid_input",
                    "提交的证明与本次单次挑战不匹配。",
                    next_action=NextAction.open_wallet,
                )

            expected_registry = pr["registry_index"]
            expected_cred_type = pr["credential_type"]
            expected_statement = json.loads(pr["statement_json"])
            expected_network = pr["network"]
            policy = json.loads(req_row["policy_snapshot_json"])

            conn.execute(
                """
                UPDATE proof_requests
                SET attempt_id = ?, attempt_lease_until = ?
                WHERE request_id = ?
                """,
                (attempt_id, lease_until, request_id),
            )
            conn.execute(
                """
                UPDATE requests
                SET proof_status = ?, business_status = ?, wait_reason = ?, next_action = ?, updated_at = ?
                WHERE request_id = ?
                """,
                (
                    ProofStatus.verifying.value,
                    BusinessStatus.processing.value,
                    WaitReason.waiting_service.value,
                    NextAction.wait_service.value,
                    now,
                    request_id,
                ),
            )

        # Step 2 (OUTSIDE SQLite lock): Layer 1 Crypto verification against Concordium verifier
        verifier_resp: dict[str, Any] | None = None
        failure_kind: str | None = None
        failure_reason: str | None = None
        try:
            verifier_resp = self.verifier.verify(presentation)
        except VerifierUnavailableError as exc:
            failure_kind = "service_error"
            failure_reason = str(exc)
        except CryptoVerificationRejectedError as exc:
            failure_kind = "verification_failed"
            failure_reason = str(exc)

        # Step 3: Layer 2 Business assertions
        receipt_obj = None
        if failure_kind is None and verifier_resp is not None:
            try:
                receipt_obj = verify_business_layer(
                    verifier_response=verifier_resp,
                    expected_challenge=expected_challenge,
                    expected_registry_index=expected_registry,
                    expected_credential_type=expected_cred_type,
                    expected_statement=expected_statement,
                    expected_network=expected_network,
                )
            except BusinessVerificationError as exc:
                failure_kind = "verification_failed"
                failure_reason = str(exc)

        # Step 4 (Short TX): Commit receipt & consume challenge atomically (raw presentation discarded!)
        finish_dt = _utc_now()
        finish_now = finish_dt.isoformat()
        with self.db.write_transaction() as conn:
            pr_now = conn.execute(
                "SELECT * FROM proof_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            req_now = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if pr_now["attempt_id"] != attempt_id or pr_now["consumed_at"] is not None:
                raise DomainError(
                    409,
                    "stale_version",
                    "验证尝试已失效或挑战已被消费，请刷新原申请。",
                    next_action=NextAction.refresh_request,
                )

            new_version = req_now["version"] + 1
            if failure_kind == "service_error":
                # Keep challenge unconsumed so renter can retry while TTL valid
                conn.execute(
                    "UPDATE proof_requests SET attempt_lease_until = NULL WHERE request_id = ?",
                    (request_id,),
                )
                conn.execute(
                    """
                    UPDATE requests
                    SET version = ?, proof_status = ?, business_status = ?,
                        wait_reason = ?, next_action = ?, updated_at = ?
                    WHERE request_id = ?
                    """,
                    (
                        new_version,
                        ProofStatus.service_error.value,
                        BusinessStatus.awaiting_proof.value,
                        WaitReason.waiting_service.value,
                        NextAction.wait_service.value,
                        finish_now,
                        request_id,
                    ),
                )
                write_audit_event(
                    conn,
                    trace_id=caller.trace_id or uuid.uuid4().hex[:12],
                    actor_type="renter",
                    event_type="request.verification_service_error",
                    outcome="service_error",
                    request_id=request_id,
                    rule_version=policy.get("ruleVersion"),
                    metadata={
                        "roomId": policy.get("roomId"),
                        "version": new_version,
                        "proofStatus": ProofStatus.service_error.value,
                        "errorCode": "verifier_unavailable",
                    },
                )
                raise DomainError(
                    503,
                    "verifier_unavailable",
                    "Concordium 验证服务暂不可用，原申请已保留，请稍后核对或重试。",
                    retryable=True,
                    next_action=NextAction.wait_service,
                )

            if failure_kind == "verification_failed" or receipt_obj is None:
                # Consume challenge on cryptographic/business rejection to prevent tampering replays
                conn.execute(
                    """
                    UPDATE proof_requests
                    SET consumed_at = ?, attempt_lease_until = NULL
                    WHERE request_id = ?
                    """,
                    (finish_now, request_id),
                )
                conn.execute(
                    """
                    UPDATE requests
                    SET version = ?, proof_status = ?, business_status = ?,
                        wait_reason = ?, next_action = ?, updated_at = ?
                    WHERE request_id = ?
                    """,
                    (
                        new_version,
                        ProofStatus.verification_failed.value,
                        BusinessStatus.failed.value,
                        WaitReason.none.value,
                        NextAction.start_new_request.value,
                        finish_now,
                        request_id,
                    ),
                )
                write_audit_event(
                    conn,
                    trace_id=caller.trace_id or uuid.uuid4().hex[:12],
                    actor_type="renter",
                    event_type="request.verification_failed",
                    outcome="failed",
                    request_id=request_id,
                    rule_version=policy.get("ruleVersion"),
                    metadata={
                        "roomId": policy.get("roomId"),
                        "version": new_version,
                        "proofStatus": ProofStatus.verification_failed.value,
                        "businessStatus": BusinessStatus.failed.value,
                        "errorCode": "verification_failed",
                    },
                )
                updated = conn.execute(
                    "SELECT * FROM requests WHERE request_id = ?", (request_id,)
                ).fetchone()
                return self._to_request_envelope(updated)

            # Verified! Atomically consume challenge & write minimal receipt (NO raw proof)
            receipt_data = {
                "receiptId": f"rcpt_{uuid.uuid4().hex[:16]}",
                "result": "verified",
                "ruleVersion": policy["ruleVersion"],
                "registryIndex": receipt_obj.registry_index,
                "credentialType": receipt_obj.credential_type,
                "blockHash": receipt_obj.block_hash,
                "verifiedAt": finish_now,
            }
            conn.execute(
                """
                UPDATE proof_requests
                SET consumed_at = ?, attempt_lease_until = NULL
                WHERE request_id = ?
                """,
                (finish_now, request_id),
            )
            conn.execute(
                """
                UPDATE requests
                SET version = ?, proof_status = ?, business_status = ?,
                    wait_reason = ?, next_action = ?, receipt_json = ?, updated_at = ?
                WHERE request_id = ?
                """,
                (
                    new_version,
                    ProofStatus.verified.value,
                    BusinessStatus.completed.value,
                    WaitReason.none.value,
                    NextAction.wait_property.value,
                    json.dumps(receipt_data, ensure_ascii=False),
                    finish_now,
                    request_id,
                ),
            )
            write_audit_event(
                conn,
                trace_id=caller.trace_id or uuid.uuid4().hex[:12],
                actor_type="renter",
                event_type="request.verified",
                outcome="verified",
                request_id=request_id,
                rule_version=policy.get("ruleVersion"),
                metadata={
                    "roomId": policy.get("roomId"),
                    "version": new_version,
                    "proofStatus": ProofStatus.verified.value,
                    "businessStatus": BusinessStatus.completed.value,
                    "waitReason": WaitReason.none.value,
                    "nextAction": NextAction.wait_property.value,
                    "blockHash": receipt_obj.block_hash,
                },
            )
            updated = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            return self._to_request_envelope(updated)

    def _record_wallet_non_proof_outcome(
        self,
        *,
        caller: CallerContext,
        request_id: str,
        outcome: str,
        now_dt: datetime,
    ) -> RequestEnvelope:
        now = now_dt.isoformat()
        with self.db.write_transaction() as conn:
            req_row = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not req_row or req_row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")

            pr = conn.execute(
                "SELECT * FROM proof_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not pr:
                raise DomainError(
                    409,
                    "consent_required",
                    "请先完成用途确认。",
                    next_action=NextAction.open_confirm_card,
                )
            if pr["consumed_at"] is not None:
                raise DomainError(
                    409,
                    "challenge_already_consumed",
                    "该申请已完成核验，状态不可覆盖。",
                    next_action=NextAction.refresh_request,
                )
            _check_proof_request_expiry(req_row["business_status"], pr["expires_at"], now_dt)

            policy = json.loads(req_row["policy_snapshot_json"])
            new_version = req_row["version"] + 1
            if outcome == "proof_not_obtained":
                proof_status = ProofStatus.proof_not_obtained
                business_status = BusinessStatus.completed
                wait_reason = WaitReason.none
                next_action = NextAction.choose_another_room
                conn.execute(
                    "UPDATE proof_requests SET consumed_at = ? WHERE request_id = ?",
                    (now, request_id),
                )
            else:  # user_cancelled
                proof_status = ProofStatus.user_cancelled
                business_status = BusinessStatus.awaiting_proof
                wait_reason = WaitReason.waiting_user
                next_action = NextAction.open_wallet

            conn.execute(
                """
                UPDATE requests
                SET version = ?, proof_status = ?, business_status = ?,
                    wait_reason = ?, next_action = ?, updated_at = ?
                WHERE request_id = ?
                """,
                (
                    new_version,
                    proof_status.value,
                    business_status.value,
                    wait_reason.value,
                    next_action.value,
                    now,
                    request_id,
                ),
            )
            write_audit_event(
                conn,
                trace_id=caller.trace_id or uuid.uuid4().hex[:12],
                actor_type="renter",
                event_type=f"request.{outcome}",
                outcome=outcome,
                request_id=request_id,
                rule_version=policy.get("ruleVersion"),
                metadata={
                    "roomId": policy.get("roomId"),
                    "version": new_version,
                    "proofStatus": proof_status.value,
                    "businessStatus": business_status.value,
                    "waitReason": wait_reason.value,
                    "nextAction": next_action.value,
                },
            )
            updated = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            return self._to_request_envelope(updated)

    # ---------- Safe Read & Multi-select Listing ----------

    def get_request(self, *, caller: CallerContext, request_id: str) -> RequestEnvelope:
        with self.db.write_transaction() as conn:
            req_row = conn.execute(
                """
                SELECT requests.*, proof_requests.expires_at AS proof_expires_at
                FROM requests
                LEFT JOIN proof_requests USING (request_id)
                WHERE requests.request_id = ?
                """,
                (request_id,),
            ).fetchone()
            if not req_row or req_row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")

            now_dt = _utc_now()
            status = req_row["business_status"]
            if status in (BusinessStatus.awaiting_confirmation.value, BusinessStatus.awaiting_proof.value):
                deadline = _parse_iso(req_row["expires_at"])
                proof_expires_at = req_row["proof_expires_at"]
                if status == BusinessStatus.awaiting_proof.value and proof_expires_at is not None:
                    deadline = min(deadline, _parse_iso(proof_expires_at))

                if deadline <= now_dt:
                    self._mark_expired_in_tx(conn, req_row, now_dt.isoformat())
                    req_row = conn.execute(
                        "SELECT * FROM requests WHERE request_id = ?", (request_id,)
                    ).fetchone()

            return self._to_request_envelope(req_row)

    def list_my_requests(
        self,
        *,
        caller: CallerContext,
        types: list[RequestAction] | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
        cursor: str | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        """Decision 3 finalized: supports multi-select `types[]` (1..6 actions) sorted by updated_at DESC."""
        if from_ts and to_ts and _parse_iso(from_ts) > _parse_iso(to_ts):
            raise DomainError(422, "invalid_input", "from 不能晚于 to。")

        clauses = ["user_id = ?"]
        params: list[Any] = [caller.user_id]
        if types:
            unique_types = list(dict.fromkeys(t.value for t in types))
            placeholders = ",".join("?" for _ in unique_types)
            clauses.append(f"action IN ({placeholders})")
            params.extend(unique_types)
        if from_ts:
            clauses.append("created_at >= ?")
            params.append(from_ts)
        if to_ts:
            clauses.append("created_at <= ?")
            params.append(to_ts)

        offset = 0
        if cursor:
            try:
                offset = int(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii"))
                if offset < 0:
                    raise ValueError("negative offset")
            except Exception as exc:
                raise DomainError(422, "invalid_input", "非法分页游标 cursor。") from exc

        where_sql = " AND ".join(clauses)
        with self.db.read() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM requests
                WHERE {where_sql}
                ORDER BY updated_at DESC, request_id DESC
                LIMIT ? OFFSET ?
                """,
                (*params, limit + 1, offset),
            ).fetchall()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        items = []
        for r in page_rows:
            policy = json.loads(r["policy_snapshot_json"])
            items.append(
                {
                    "requestId": r["request_id"],
                    "version": r["version"],
                    "action": r["action"],
                    "summary": f"{policy.get('roomId', '')} {policy.get('roomName', '')}".strip() or r["action"],
                    "proofStatus": r["proof_status"],
                    "businessStatus": r["business_status"],
                    "waitReason": r["wait_reason"],
                    "nextAction": r["next_action"],
                    "updatedAt": r["updated_at"],
                    "cardRef": {"kind": "request", "id": r["request_id"]},
                }
            )
        next_cursor = (
            base64.urlsafe_b64encode(str(offset + len(page_rows)).encode("ascii")).decode("ascii")
            if has_more
            else None
        )
        return {"ok": True, "items": items, "nextCursor": next_cursor}

    # ---------- Property Occupancy and Tenant Residency ----------

    def confirm_occupancy(
        self,
        *,
        caller: PropertyCaller,
        occupancy_id: str,
        expected_version: int,
        operation_id: str,
    ) -> OccupancyConfirmation:
        principal = f"property:{caller.property_id}"
        action = "occupancy_confirm"
        payload_hash = _canonical_hash({"occupancyId": occupancy_id, "expectedVersion": expected_version})

        with self.db.write_transaction() as conn:
            occupancy = conn.execute(
                """
                SELECT occupancies.version, occupancies.confirmed_at, leases.room_id,
                       leases.status AS lease_status, leases.starts_at, leases.ends_at,
                       leases.holder_ref, credential_issues.issue_id
                FROM occupancies
                JOIN leases USING (lease_id)
                LEFT JOIN credential_issues USING (occupancy_id)
                WHERE occupancies.occupancy_id = ? AND leases.property_id = ?
                """,
                (occupancy_id, caller.property_id),
            ).fetchone()
            if occupancy is None:
                raise DomainError(404, "not_found_or_not_owned", "入住记录不存在或无权访问。")

            operation = conn.execute(
                "SELECT payload_hash FROM operations WHERE principal = ? AND action = ? AND operation_id = ?",
                (principal, action, operation_id),
            ).fetchone()
            if operation is not None:
                if operation["payload_hash"] != payload_hash:
                    raise DomainError(409, "idempotency_conflict", "相同的 Idempotency-Key 不能用于不同的入住确认。")
                return OccupancyConfirmation(
                    occupancyId=occupancy_id,
                    version=occupancy["version"],
                    confirmedAt=occupancy["confirmed_at"],
                    credentialIssueId=occupancy["issue_id"],
                )

            if occupancy["version"] != expected_version or occupancy["confirmed_at"] is not None:
                raise DomainError(409, "stale_version", "入住记录已更新，请刷新后再确认。")

            now_dt = _utc_now()
            if occupancy["lease_status"] != "active" or not (
                _parse_iso(occupancy["starts_at"]) <= now_dt < _parse_iso(occupancy["ends_at"])
            ):
                raise DomainError(409, "lease_not_active", "租约未生效或已失效，请核对租约后再确认入住。")

            now = now_dt.isoformat()
            issue_id = f"issue_{uuid.uuid4().hex[:16]}"
            new_version = occupancy["version"] + 1
            conn.execute(
                "UPDATE occupancies SET version = ?, confirmed_at = ? WHERE occupancy_id = ?",
                (new_version, now, occupancy_id),
            )
            conn.execute(
                """
                INSERT INTO credential_issues (issue_id, occupancy_id, holder_ref, status, created_at)
                VALUES (?, ?, ?, 'pending_issuance', ?)
                """,
                (issue_id, occupancy_id, occupancy["holder_ref"], now),
            )
            conn.execute(
                """
                INSERT INTO operations (principal, action, operation_id, payload_hash,
                                        resource_kind, resource_id, status, created_at)
                VALUES (?, ?, ?, ?, 'occupancy', ?, 'committed', ?)
                """,
                (principal, action, operation_id, payload_hash, occupancy_id, now),
            )
            write_audit_event(
                conn,
                trace_id=caller.trace_id,
                actor_type="property",
                event_type="property.occupancy_confirmed",
                outcome="pending_issuance",
                operation_id=operation_id,
                metadata={"roomId": occupancy["room_id"], "version": new_version},
            )
            return OccupancyConfirmation(
                occupancyId=occupancy_id,
                version=new_version,
                confirmedAt=now,
                credentialIssueId=issue_id,
            )

    def get_residency_status(self, *, caller: CallerContext) -> ResidencyStatus:
        now = _utc_now().isoformat()
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT credential_issues.status
                FROM leases
                JOIN occupancies USING (lease_id)
                JOIN credential_issues USING (occupancy_id)
                WHERE leases.user_id = ? AND leases.property_id = ? AND leases.status = 'active'
                      AND leases.starts_at <= ? AND leases.ends_at > ?
                      AND occupancies.confirmed_at IS NOT NULL
                ORDER BY occupancies.confirmed_at DESC, occupancies.occupancy_id DESC
                LIMIT 1
                """,
                (caller.user_id, self.catalog.community["id"], now, now),
            ).fetchone()
        if row is None:
            return ResidencyStatus()
        return ResidencyStatus(occupancyStatus="confirmed", credentialStatus=row["status"])

    # ---------- Internal Write-Unknown Reconciliation ----------

    def lookup_operation(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        action: RequestAction,
    ) -> dict[str, Any]:
        if caller.actor_type != "agent":
            raise DomainError(403, "permission_denied", "仅受控 Agent 运行时可调用内部操作核对接口。")

        with self.db.read() as conn:
            op = conn.execute(
                """
                SELECT * FROM operations
                WHERE principal = ? AND action = ? AND operation_id = ?
                """,
                (caller.principal, action.value, operation_id),
            ).fetchone()
            if not op:
                return {
                    "ok": True,
                    "found": False,
                    "operationId": operation_id,
                    "action": action.value,
                    "status": "not_found",
                    "resourceId": None,
                }
            return {
                "ok": True,
                "found": True,
                "operationId": operation_id,
                "action": action.value,
                "status": op["status"],
                "resourceKind": op["resource_kind"],
                "resourceId": op["resource_id"],
                "createdAt": op["created_at"],
            }

    # ---------- Helpers ----------

    def _mark_expired_in_tx(self, conn: Any, req_row: Any, now: str) -> None:
        conn.execute(
            """
            UPDATE requests
            SET version = version + 1, proof_status = ?, business_status = ?,
                wait_reason = ?, next_action = ?, updated_at = ?
            WHERE request_id = ?
            """,
            (
                ProofStatus.expired.value,
                BusinessStatus.expired.value,
                WaitReason.none.value,
                NextAction.start_new_request.value,
                now,
                req_row["request_id"],
            ),
        )

    def _to_request_envelope(self, row: Any) -> RequestEnvelope:
        policy = json.loads(row["policy_snapshot_json"])
        receipt = json.loads(row["receipt_json"]) if row["receipt_json"] else None
        data: dict[str, Any] = {
            "roomId": policy.get("roomId"),
            "roomName": policy.get("roomName"),
            "monthlyRent": policy.get("monthlyRent"),
            "minimumMonthlyIncome": policy.get("minimumMonthlyIncome"),
            "currency": policy.get("currency", "USD"),
            "ruleVersion": policy.get("ruleVersion"),
            "expiresAt": row["expires_at"],
        }
        if receipt:
            data["verifiedAt"] = receipt.get("verifiedAt")
            data["receiptId"] = receipt.get("receiptId")
            data["blockHash"] = receipt.get("blockHash")

        return RequestEnvelope(
            ok=True,
            contractVersion=self.settings.zrent_contract_version,
            requestId=row["request_id"],
            version=row["version"],
            action=RequestAction(row["action"]),
            proofStatus=ProofStatus(row["proof_status"]),
            businessStatus=BusinessStatus(row["business_status"]),
            calendarSyncStatus=CalendarSyncStatus(row["calendar_sync_status"]),
            waitReason=WaitReason(row["wait_reason"]),
            nextAction=NextAction(row["next_action"]),
            cardRef=CardRef(kind="request", id=row["request_id"]),
            verificationUrl=f"/verify/{row['request_id']}",
            data=data,
        )
