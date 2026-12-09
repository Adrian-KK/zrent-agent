"""Core ZRent S1 business service: transactional requests, idempotency, consent, ZK verification & conversations."""
import base64
import hashlib
import json
import logging
import sqlite3
import secrets
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import ValidationError

from app.audit.logger import write_audit_event
from app.explorer import testnet_transaction_url
from app.business.catalog import RULE_VERSION, RoomCatalog
from app.business.contracts import (
    BusinessStatus,
    CalendarSyncStatus,
    CardRef,
    FACILITY_ACTIONS,
    FacilityBookingTarget,
    FacilityCancelTarget,
    FacilityRescheduleTarget,
    HistoryClearResult,
    NextAction,
    OccupancyConfirmation,
    OccupancyLookup,
    OccupancyRevocation,
    ParkingTarget,
    ProofStatus,
    PublicReview,
    PublicReviewList,
    RequestAction,
    RequestEnvelope,
    ResidenceAssociation,
    ResidencyStatus,
    ResidentReviewTarget,
    ReviewDraftCreateBody,
    ReviewDraftResult,
    ReviewDraftUpdateBody,
    WaitReason,
)
from app.business.facilities import read_facility_catalog
from app.business.facility_calendar import CalendarAvailability
from app.business.facility_capacity import (
    CapacityConflict, CapacityConsistencyError, claim_capacity_slot, ensure_facility_slot, release_capacity_slot,
)
from app.business.facility_contracts import (
    facility_validation_message,
    BookingAction, BookingDetailResponse, BookingStatus, FACILITY_CONTRACT_VERSION,
    FacilityBlackoutChange, FacilityBlackoutCreate, FacilityBlackoutLift,
    FacilityCatalogQuery, FacilityCatalogResponse, FacilityResourceRuleChange, FacilityResourceRuleUpdate,
    FacilitySlot, FacilitySlotQuery, FacilitySlotQueryResponse,
)
from app.business.facility_slots import FacilitySlotQueries, SlotQueryError
from app.business.facility_time import HOUR, NEW_YORK, iter_open_intervals, new_york_text, utc_text
from app.config import Settings
from app.db.database import Database
from app.db.facility_projection import calendar_sync_status, queue_projection, refresh_request_calendar
from app.issuer.configuration import wallet_issuer_configured
from app.issuer.residence_status import ResidenceIssue, ResidenceStatus, ResidenceStatusReader
from app.payments.store import has_confirmed_payment
from app.trust.badge import AgentBadgeGate, BadgeCheckError
from app.zk.verifier import (
    BusinessVerificationError,
    CryptoVerificationRejectedError,
    CryptoVerifierClient,
    HttpConcordiumVerifier,
    RESIDENCE_CREDENTIAL_TYPE,
    VerifierUnavailableError,
    build_income_policy,
    build_residence_statement,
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
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.next_action = next_action
        self.headers = headers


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


@dataclass(frozen=True)
class ResidenceBinding:
    building_id: str
    holder_key_hash: str
    valid_until: datetime
    issue_id: str
    occupancy_id: str
    issue: ResidenceIssue


FACILITY_PRESENTATION = "facility_presentation"
FACILITY_PROOF_ACTIONS = FACILITY_ACTIONS - {RequestAction.facility_cancel}
FACILITY_BOOKING_CHANGES = {RequestAction.facility_cancel, RequestAction.facility_reschedule}
logger = logging.getLogger(__name__)
CREDENTIAL_POLICY_KEYS = ("registryIndex", "registrySubindex", "credentialType", "network", "statement")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _facility_digests(
    req: Any, policy: dict[str, Any], consent_id: str, confirmed_version: int, challenge: str,
) -> tuple[str, str]:
    target = {"action": req["action"], "target": json.loads(req["target_json"])}
    return _canonical_hash(target), _canonical_hash({
        **target, "userId": req["user_id"], "requestId": req["request_id"], "consentId": consent_id,
        "confirmedVersion": confirmed_version, "ruleVersion": policy["ruleVersion"],
        "expectedCredentialPolicy": {key: policy[key] for key in CREDENTIAL_POLICY_KEYS},
        "challenge": challenge,
    })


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


def _check_request_not_superseded(req: Any) -> None:
    if req["business_status"] == BusinessStatus.stale_version.value:
        if req["action"] in FACILITY_BOOKING_CHANGES:
            raise _stale_facility_booking()
        raise DomainError(
            409, "stale_version", "评价草稿已改版，请使用当前版本的申请。",
            next_action=NextAction.refresh_request,
        )


def _require_proof_action(req: Any) -> None:
    if req["action"] == RequestAction.facility_cancel:
        raise DomainError(422, "proof_not_required", "Facility cancellation does not require a wallet proof.")


def _stale_facility_booking() -> DomainError:
    return DomainError(
        409, "stale_version", "Refresh the original booking before confirming.",
        next_action=NextAction.refresh_request,
    )


def _facility_draft_operation_id(run_id: str, action: RequestAction) -> str:
    return "op_" + hashlib.sha256(f"{run_id}:1:{action.value}".encode()).hexdigest()


def _facility_slot_delta(old: set[tuple[str, str]], new: set[tuple[str, str]]) -> tuple[
    list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]],
]:
    return sorted(old & new), sorted(new - old), sorted(old - new)


class ZRentService:
    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        catalog: RoomCatalog,
        verifier: CryptoVerifierClient,
        badge_gate: AgentBadgeGate,
        facility_clock: Callable[[], datetime] | None = None,
        facility_calendar: CalendarAvailability | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.catalog = catalog
        self.verifier = verifier
        self.badge_gate = badge_gate
        self.facility_clock = facility_clock or _utc_now
        self.residence_status = ResidenceStatusReader(settings, clock=self.facility_clock)
        token = settings.zrent_calendar_agent_token
        self.facility_queries = FacilitySlotQueries(
            db, facility_calendar or CalendarAvailability(
                settings.zrent_calendar_agent_url, token.get_secret_value() if token else None,
            ), self.facility_clock, settings.zrent_facility_calendar_map, settings.zrent_facility_local_schedule,
        )

    def list_facilities(self, query: FacilityCatalogQuery) -> FacilityCatalogResponse:
        day = date.fromisoformat(query.date) if query.date else self.facility_clock().astimezone(NEW_YORK).date()
        return read_facility_catalog(self.db, day, query.type)

    def change_facility_rule(
        self, caller: PropertyCaller, facility_id: str, operation_id: str,
        body: FacilityBlackoutCreate | FacilityBlackoutLift | FacilityResourceRuleUpdate,
        *, blackout_id: str | None = None,
    ) -> FacilityBlackoutChange | FacilityResourceRuleChange:
        if not self.settings.zrent_enable_facilities:
            raise DomainError(422, "unsupported_action", "社区设施功能当前未启用。")
        if not operation_id.strip() or len(operation_id) > 128:
            raise DomainError(422, "invalid_input", "Invalid Idempotency-Key.")
        action = {
            FacilityBlackoutCreate: "facility.blackout_created",
            FacilityBlackoutLift: "facility.blackout_lifted",
            FacilityResourceRuleUpdate: "facility.resource_rule_changed",
        }[type(body)]
        resource_update = isinstance(body, FacilityResourceRuleUpdate)
        principal = f"property:{caller.property_id}"
        payload = body.model_dump(mode="json")
        if isinstance(body, FacilityBlackoutCreate):
            payload.update(startAt=utc_text(body.startAt), endAt=utc_text(body.endAt))
        payload_hash = _canonical_hash({"facilityId": facility_id, "blackoutId": blackout_id, "body": payload})
        with self.db.write_transaction() as conn:
            rule = conn.execute("""
                SELECT f.enabled, r.* FROM facilities f JOIN facility_rule_versions r
                  ON r.facility_id = f.facility_id AND r.rule_version = f.current_rule_version
                WHERE f.facility_id = ? AND f.community_id = ?
            """, (facility_id, caller.property_id)).fetchone()
            if rule is None:
                raise DomainError(404, "not_found_or_not_owned", "Facility not found.")
            operation = conn.execute("""
                SELECT payload_hash, result_json FROM operations
                WHERE principal = ? AND action = ? AND operation_id = ?
            """, (principal, action, operation_id)).fetchone()
            if operation is not None:
                if operation["payload_hash"] != payload_hash:
                    raise DomainError(409, "idempotency_conflict", "Idempotency-Key already used for different parameters.")
                response_model = FacilityResourceRuleChange if resource_update else FacilityBlackoutChange
                return response_model.model_validate_json(operation["result_json"])
            if rule["rule_version"] != body.expectedRuleVersion:
                raise DomainError(409, "stale_version", "Refresh the facility rule version.", next_action=NextAction.refresh_request)

            now = self.facility_clock()
            stamp = utc_text(now)
            version = rule["rule_version"] + 1
            windows = [(int(window["startLocal"][:2]), int(window["endLocal"][:2]))
                       for window in json.loads(rule["opening_windows_json"])]
            resource_rules = json.loads(rule["resource_rules_json"])
            # Insert the immutable rule first so a blackout can reference it in this transaction.
            if resource_update:
                response, affected = self._update_facility_resource_rule(
                    conn, facility_id, body, resource_rules, version, stamp,
                )
            conn.execute("""
                INSERT INTO facility_rule_versions (
                    facility_id, rule_version, opening_windows_json, allowed_durations_json,
                    resource_rules_json, effective_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (facility_id, version, rule["opening_windows_json"], rule["allowed_durations_json"],
                  json.dumps(resource_rules), stamp, stamp))
            if not resource_update:
                response, affected = self._change_facility_blackout(
                    conn, facility_id, body, blackout_id, version, now, windows,
                )
            conn.execute("UPDATE facilities SET current_rule_version = ? WHERE facility_id = ?", (version, facility_id))
            if rule["enabled"]:
                affected.update(self._refresh_facility_capacity_slots(conn, facility_id, version, now, windows))
            # A projected capacity hour can exist before its first allocation creates a capacity row.
            affected.update((row[0], row[1]) for row in conn.execute("""
                SELECT p.resource_id, p.slot_start_utc FROM facility_calendar_projections p
                JOIN facility_resources r USING (resource_id)
                JOIN facility_slots s USING (resource_id, slot_start_utc)
                LEFT JOIN facility_capacity_slots c USING (resource_id, slot_start_utc)
                WHERE r.facility_id = ? AND r.kind = 'capacity' AND s.slot_end_utc > ? AND c.resource_id IS NULL
            """, (facility_id, stamp)))
            for resource_id, hour in sorted(affected):
                if not self.facility_queries.is_site_resource(resource_id):
                    queue_projection(conn, resource_id, hour, stamp)

            conn.execute("""
                INSERT INTO operations (
                    principal, action, operation_id, payload_hash, resource_kind, resource_id,
                    status, created_at, updated_at, result_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'committed', ?, ?, ?)
            """, (principal, action, operation_id, payload_hash,
                  "facility_resource" if resource_update else "facility_blackout",
                  response.resourceId if resource_update else response.blackoutId,
                  stamp, stamp, response.model_dump_json()))
            write_audit_event(
                conn, trace_id=caller.trace_id, actor_type="property", event_type=action, outcome="committed",
                operation_id=operation_id, rule_version=version, created_at=stamp,
            )
            return response

    @staticmethod
    def _facility_rule_resource(conn: Any, facility_id: str, resource_id: str) -> sqlite3.Row:
        resource = conn.execute("""
            SELECT * FROM facility_resources WHERE facility_id = ? AND resource_id = ?
        """, (facility_id, resource_id)).fetchone()
        if resource is None:
            raise DomainError(404, "not_found_or_not_owned", "Facility resource not found.")
        return resource

    @staticmethod
    def _protect_facility_bookings(
        conn: Any, facility_id: str, resource_id: str | None, stamp: str,
        *, start: str | None = None, end: str | None = None,
    ) -> None:
        if conn.execute("""
            SELECT 1 FROM facility_bookings b
            WHERE b.facility_id = :facility AND b.status = 'confirmed' AND b.end_utc > :now
              AND (:start IS NULL OR (b.start_utc < :end AND b.end_utc > :start))
              AND (:resource IS NULL OR b.selected_resource_id = :resource
                   OR :resource IN (SELECT value FROM json_each(b.atomic_resource_ids_json)))
            LIMIT 1
        """, {"facility": facility_id, "resource": resource_id, "now": stamp, "start": start, "end": end}).fetchone():
            raise DomainError(409, "slot_conflict", "Resolve affected confirmed bookings before changing the rule.")

    def _update_facility_resource_rule(
        self, conn: Any, facility_id: str, body: FacilityResourceRuleUpdate,
        resource_rules: dict, version: int, stamp: str,
    ) -> tuple[FacilityResourceRuleChange, set[tuple[str, str]]]:
        resource = self._facility_rule_resource(conn, facility_id, body.resourceId)
        if body.capacity is not None and resource["kind"] != "capacity":
            raise DomainError(422, "invalid_input", "Only capacity resources accept a capacity change.")
        capacity = body.capacity if body.capacity is not None else resource["capacity"]
        enabled = body.enabled if body.enabled is not None else bool(resource["enabled"])
        enabled_changed = enabled != bool(resource["enabled"])
        if not enabled_changed and capacity == resource["capacity"]:
            raise DomainError(422, "invalid_input", "The resource rule is already in effect.")
        if enabled_changed and not enabled:
            self._protect_facility_bookings(conn, facility_id, body.resourceId, stamp)
        if capacity < resource["capacity"] and conn.execute("""
            SELECT 1 FROM facility_capacity_slots c JOIN facility_slots s USING (resource_id, slot_start_utc)
            WHERE c.resource_id = ? AND s.slot_end_utc > ? AND c.reserved > ? LIMIT 1
        """, (body.resourceId, stamp, capacity)).fetchone():
            raise DomainError(409, "slot_conflict", "Resolve affected confirmed bookings before lowering capacity.")
        conn.execute("""
            UPDATE facility_resources SET capacity = ?, enabled = ? WHERE resource_id = ?
        """, (capacity, enabled, body.resourceId))
        resource_rules[body.resourceId] = {
            **resource_rules.get(body.resourceId, {}), "kind": resource["kind"], "capacity": capacity, "enabled": enabled,
        }
        affected = set()
        if enabled_changed and resource["kind"] != "composite":
            affected.update((body.resourceId, row[0]) for row in conn.execute("""
                SELECT slot_start_utc FROM facility_slots WHERE resource_id = ? AND slot_end_utc > ?
            """, (body.resourceId, stamp)))
        return FacilityResourceRuleChange(
            facilityId=facility_id, ruleVersion=version, resourceId=body.resourceId, capacity=capacity, enabled=enabled,
        ), affected

    def _change_facility_blackout(
        self, conn: Any, facility_id: str, body: FacilityBlackoutCreate | FacilityBlackoutLift,
        blackout_id: str | None, version: int, now: datetime, windows: list[tuple[int, int]],
    ) -> tuple[FacilityBlackoutChange, set[tuple[str, str]]]:
        stamp = utc_text(now)
        if isinstance(body, FacilityBlackoutCreate):
            resource_id = body.resourceId
            if resource_id is not None:
                self._facility_rule_resource(conn, facility_id, resource_id)
            start, end = utc_text(body.startAt), utc_text(body.endAt)
            self._protect_facility_bookings(conn, facility_id, resource_id, stamp, start=start, end=end)
            blackout_id = "blk_" + uuid.uuid4().hex
            inserted = conn.execute("""
                INSERT INTO facility_blackouts (
                    blackout_id, facility_id, resource_id, start_utc, end_utc, status, version,
                    rule_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', 1, ?, ?, ?) ON CONFLICT DO NOTHING
            """, (blackout_id, facility_id, resource_id, start, end, version, stamp, stamp))
            if inserted.rowcount != 1:
                raise DomainError(409, "slot_conflict", "An active blackout already covers this resource and interval.")
            status, blackout_version = "active", 1
        else:
            blackout = conn.execute("""
                SELECT * FROM facility_blackouts WHERE facility_id = ? AND blackout_id = ?
            """, (facility_id, blackout_id)).fetchone()
            if blackout is None:
                raise DomainError(404, "not_found_or_not_owned", "Facility blackout not found.")
            if blackout["status"] != "active" or blackout["version"] != body.expectedVersion:
                raise DomainError(409, "stale_version", "Refresh the blackout version.", next_action=NextAction.refresh_request)
            conn.execute("""
                UPDATE facility_blackouts SET status = 'lifted', version = version + 1,
                    rule_version = ?, updated_at = ? WHERE blackout_id = ?
            """, (version, stamp, blackout_id))
            resource_id, start, end = blackout["resource_id"], blackout["start_utc"], blackout["end_utc"]
            status, blackout_version = "lifted", blackout["version"] + 1

        start_dt, end_dt = map(_parse_iso, (start, end))
        current_hour = now.replace(minute=0, second=0, microsecond=0)
        affected = set()
        if end_dt > current_hour:
            resources = conn.execute("""
                SELECT resource_id FROM facility_resources
                WHERE facility_id = ? AND kind <> 'composite' AND (? IS NULL OR resource_id = ?)
            """, (facility_id, resource_id, resource_id)).fetchall()
            for hour, _ in iter_open_intervals(
                max(start_dt, current_hour), end_dt, 60, now=current_hour - HOUR, opening_windows=windows,
            ):
                hour_key = utc_text(hour)
                for resource in resources:
                    key = (resource["resource_id"], hour_key)
                    ensure_facility_slot(conn, *key)
                    affected.add(key)
        return FacilityBlackoutChange(
            blackoutId=blackout_id, facilityId=facility_id, ruleVersion=version, version=blackout_version,
            resourceId=resource_id, status=status, startAt=new_york_text(start_dt), endAt=new_york_text(end_dt),
        ), affected

    @staticmethod
    def _refresh_facility_capacity_slots(
        conn: Any, facility_id: str, version: int, now: datetime, windows: list[tuple[int, int]],
    ) -> set[tuple[str, str]]:
        slots = conn.execute("""
            SELECT c.*, r.capacity AS current_capacity, s.slot_end_utc
            FROM facility_capacity_slots c
            JOIN facility_resources r USING (resource_id)
            JOIN facility_slots s USING (resource_id, slot_start_utc)
            WHERE r.facility_id = ? AND r.kind = 'capacity' AND r.enabled = 1 AND c.slot_start_utc > ?
              AND NOT EXISTS (
                SELECT 1 FROM facility_blackouts b
                WHERE b.facility_id = r.facility_id AND b.status = 'active'
                  AND (b.resource_id IS NULL OR b.resource_id = r.resource_id)
                  AND b.start_utc < s.slot_end_utc AND b.end_utc > s.slot_start_utc
              )
        """, (facility_id, utc_text(now))).fetchall()
        changed = set()
        for slot in slots:
            start, end = map(_parse_iso, (slot["slot_start_utc"], slot["slot_end_utc"]))
            if next(iter_open_intervals(start, end, 60, now=now, opening_windows=windows), None) is None:
                continue
            if slot["reserved"] > slot["current_capacity"]:
                raise DomainError(409, "slot_conflict", "Resolve affected confirmed bookings before lowering capacity.")
            key = (slot["resource_id"], slot["slot_start_utc"])
            conn.execute("""
                UPDATE facility_capacity_slots SET capacity = ?, rule_version = ?
                WHERE resource_id = ? AND slot_start_utc = ?
            """, (slot["current_capacity"], version, *key))
            if slot["capacity"] != slot["current_capacity"] or slot["rule_version"] != version:
                changed.add(key)
        return changed

    async def query_facility_slots(self, caller: CallerContext, query: FacilitySlotQuery) -> FacilitySlotQueryResponse:
        try:
            return await self.facility_queries.query(caller.user_id, query)
        except SlotQueryError as exc:
            if exc.code == "invalid_input":
                raise DomainError(422, exc.code, str(exc)) from None
            if exc.code == "rate_limited":
                raise DomainError(
                    429, exc.code, "Facility query limit reached.", retryable=True,
                    next_action=NextAction.wait_service, headers={"Retry-After": str(exc.retry_after)},
                ) from None
            raise DomainError(
                503, "availability_unknown", "Facility availability could not be checked.",
                retryable=True, next_action=NextAction.wait_service,
            ) from None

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

    def list_conversations(
        self, *, caller: CallerContext, before: str | None, limit: int,
    ) -> dict[str, Any]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT c.conversation_id, c.created_at, MAX(r.updated_at) AS last_activity,
                       COUNT(r.run_id) AS turn_count
                FROM conversations c
                JOIN conversation_runs r ON r.conversation_id = c.conversation_id AND r.user_id = c.user_id
                WHERE c.user_id = ? AND c.status = 'active'
                  AND (? IS NULL OR (c.created_at, c.conversation_id) < (
                    SELECT created_at, conversation_id FROM conversations
                    WHERE user_id = ? AND conversation_id = ?
                  ))
                GROUP BY c.conversation_id, c.created_at
                ORDER BY c.created_at DESC, c.conversation_id DESC
                LIMIT ?
                """,
                (caller.user_id, before, caller.user_id, before, limit + 1),
            ).fetchall()
        page = rows[:limit]
        return {
            "items": [
                {"conversationId": row["conversation_id"], "createdAt": row["created_at"],
                 "lastActivityAt": row["last_activity"], "turnCount": row["turn_count"]}
                for row in page
            ],
            "nextBefore": page[-1]["conversation_id"] if len(rows) > limit else None,
        }

    def archive_chats(self, caller: CallerContext, conversation_id: str | None) -> dict:
        if caller.actor_type != "renter":
            raise DomainError(403, "permission_denied", "Renter access required.")
        with self.db.write_transaction() as conn:
            params = (caller.user_id, conversation_id, conversation_id)
            where = "user_id = ? AND (? IS NULL OR conversation_id = ?)"
            if conn.execute(f"SELECT 1 FROM conversation_runs WHERE {where} AND status = 'running'", params).fetchone():
                raise DomainError(409, "run_in_progress", "Finish the active turn before removing this chat.")
            changed = conn.execute(f"UPDATE conversations SET status = 'archived' WHERE {where} AND status = 'active'", params)
            return {"removed": changed.rowcount}

    def list_conversation_runs(
        self, *, caller: CallerContext, conversation_id: str, before: str | None, limit: int,
    ) -> dict[str, Any]:
        with self.db.read() as conn:
            owned = conn.execute(
                "SELECT 1 FROM conversations WHERE conversation_id = ? AND user_id = ? AND status = 'active'",
                (conversation_id, caller.user_id),
            ).fetchone()
            if owned is None:
                raise DomainError(404, "not_found_or_not_owned", "会话不存在或无权访问。")
            rows = conn.execute(
                """
                SELECT * FROM conversation_runs
                WHERE conversation_id = ? AND user_id = ?
                  AND (? IS NULL OR (created_at, run_id) < (
                    SELECT created_at, run_id FROM conversation_runs
                    WHERE conversation_id = ? AND user_id = ? AND run_id = ?
                  ))
                ORDER BY created_at DESC, run_id DESC
                LIMIT ?
                """,
                (conversation_id, caller.user_id, before, conversation_id, caller.user_id, before, limit + 1),
            ).fetchall()
        page = rows[:limit]
        return {
            "items": [self._format_run(row) for row in page],
            "nextBefore": page[-1]["run_id"] if len(rows) > limit else None,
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
        reply_locale: str = "en",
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
                    run_id, conversation_id, user_id, client_message_id, text_hash, reply_locale,
                    status, wait_reason, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'running', 'none', NULL, ?, ?)
                """,
                (run_id, conversation_id, caller.user_id, client_message_id, text_hash, reply_locale, now, now),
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
        reconcile_facility: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now().isoformat()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE conversation_runs
                SET status = ?, wait_reason = ?, result_json = ?, error_code = ?, updated_at = ?
                WHERE run_id = ? AND (
                    status = 'running' OR (? AND status = 'waiting' AND error_code = 'operation_outcome_unknown')
                )
                """,
                (
                    status,
                    wait_reason.value,
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                    error_code,
                    now,
                    run_id,
                    reconcile_facility,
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
            "replyLocale": row["reply_locale"],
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
        action: RequestAction | Literal["parking_exclusive"],
        target: dict[str, Any],
        operation_id: str,
    ) -> tuple[int, RequestEnvelope]:
        if action == "parking_exclusive":
            raise DomainError(422, "unsupported_action", "专属停车尚未启用，当前租住记录未提供可核验的专属权益。")

        facility = action in FACILITY_ACTIONS
        if facility and not self.settings.zrent_enable_facilities:
            raise DomainError(
                422,
                "unsupported_action",
                "社区设施预约功能当前未启用（ZRENT_ENABLE_FACILITIES=false）。",
            )

        if action not in (
            RequestAction.income_precheck, RequestAction.parking_general,
            RequestAction.resident_review,
        ) and not facility:
            raise DomainError(422, "unsupported_action", f"当前 S1 阶段暂未开放动作 {action.value}。")

        self.check_agent_badge(caller)
        if action == RequestAction.income_precheck:
            policy = self._income_policy(target)
            canonical_target = {"roomId": policy["roomId"]}
        else:
            model = {
                RequestAction.parking_general: ParkingTarget,
                RequestAction.resident_review: ResidentReviewTarget,
                RequestAction.facility_booking: FacilityBookingTarget,
                RequestAction.facility_cancel: FacilityCancelTarget,
                RequestAction.facility_reschedule: FacilityRescheduleTarget,
            }[action]
            try:
                canonical_target = model.model_validate(target).model_dump(mode="json", exclude_none=True)
            except ValidationError as exc:
                message = (facility_validation_message(exc.errors(), prefix="target") if facility
                           else f"{action.value} 的 target 参数不符合契约。")
                raise DomainError(422, "invalid_input", message) from None

        if facility and (not operation_id.strip() or len(operation_id) > 128):
            raise DomainError(422, "invalid_input", "Invalid Idempotency-Key.")
        payload = {"action": action.value, "target": canonical_target}
        if facility:
            payload.update(pathObjectId=canonical_target.get("bookingId"),
                           expectedVersion=canonical_target.get("expectedVersion"), purpose=action.value)
        payload_hash = _canonical_hash(payload)
        with self.db.write_transaction() as conn:
            existing = self._find_operation(conn, caller, action.value, operation_id, payload_hash)
            if existing:
                if facility and existing["result_json"]:
                    return 200, RequestEnvelope.model_validate_json(existing["result_json"])
                row = conn.execute("SELECT * FROM requests WHERE request_id = ?", (existing["resource_id"],)).fetchone()
                return 200, self._to_request_envelope(row, conn)

            now_dt = self.facility_clock() if facility else _utc_now()
            status_code = 201
            if facility:
                target, policy, expiry = self._freeze_facility_target(conn, caller, action, canonical_target, now_dt)
                row = self._create_request_in_tx(
                    conn, caller, action, target, policy, now_dt, operation_id, latest_expiry=expiry,
                )
            elif action == RequestAction.income_precheck:
                self._check_income_probing(conn, caller, canonical_target["roomId"], now_dt)
                policy["registryIndex"] = self._next_income_registry(conn, caller.user_id, now_dt)
                row = self._create_request_in_tx(conn, caller, action, canonical_target, policy, now_dt, operation_id)
            elif action == RequestAction.parking_general:
                policy = self._residence_policy(conn, caller, action, canonical_target, now_dt)
                target = {"zoneId": policy["zoneId"]}
                row = self._create_request_in_tx(conn, caller, action, target, policy, now_dt, operation_id)
            else:
                draft = self._get_review_draft(conn, caller, canonical_target["draftId"])
                self._check_review_version(draft, canonical_target["draftVersion"])
                row = conn.execute("SELECT * FROM requests WHERE request_id = ?", (draft["request_id"],)).fetchone()
                status_code = 200

            envelope = self._to_request_envelope(row, conn)
            self._record_request_operation(
                conn, caller, action.value, operation_id, payload_hash, row["request_id"], now_dt,
                result_json=envelope.model_dump_json() if facility else None,
            )
            return status_code, envelope

    def _freeze_facility_target(
        self, conn: Any, caller: CallerContext, action: RequestAction, args: dict[str, Any], now: datetime,
    ) -> tuple[dict[str, Any], dict[str, Any], datetime]:
        target = {}
        if action in FACILITY_PROOF_ACTIONS:
            target = self._freeze_facility_offer(conn, caller, args["slotOfferId"], now)
        if action in FACILITY_BOOKING_CHANGES:
            old = self._facility_booking_row(conn, args["bookingId"])
            if not old or old["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "Booking not found.")
            old_slot = self._facility_booking_snapshot(old)
            if action == RequestAction.facility_reschedule:
                if target["facilityId"] != old_slot["facilityId"]:
                    raise DomainError(422, "invalid_input", "Rescheduling must keep the same facility.")
                if (
                    sorted(target["resourceIds"]) == sorted(old_slot["resourceIds"])
                    and target["startUtc"] == old_slot["startUtc"] and target["endUtc"] == old_slot["endUtc"]
                ):
                    raise DomainError(422, "invalid_input", "Select a different time or resource.")
            else:
                target["ruleVersion"] = old_slot["ruleVersion"]
            target.update(bookingId=args["bookingId"], expectedVersion=args["expectedVersion"], oldSlot=old_slot)
        starts = [_parse_iso(target["startUtc"])] if "startUtc" in target else []
        if "oldSlot" in target:
            starts.append(_parse_iso(target["oldSlot"]["startUtc"]))
        policy = {"scope": action.value, "ruleVersion": target["ruleVersion"]}
        if action in FACILITY_PROOF_ACTIONS:
            policy.update(
                registryIndex=self.settings.zrent_residence_registry_index,
                registrySubindex=self.settings.zrent_residence_registry_subindex,
                credentialType=RESIDENCE_CREDENTIAL_TYPE,
                network=self.settings.zrent_concordium_network,
                statement=build_residence_statement(self.catalog.community_buildings),
            )
        return target, policy, min(starts)

    @staticmethod
    def _facility_booking_row(conn: Any, booking_id: str) -> Any:
        return conn.execute("SELECT * FROM facility_bookings WHERE booking_id = ?", (booking_id,)).fetchone()

    @staticmethod
    def _facility_booking_snapshot(booking: Any) -> dict[str, Any]:
        return {
            "facilityId": booking["facility_id"], "resourceId": booking["selected_resource_id"],
            "resourceIds": json.loads(booking["atomic_resource_ids_json"]), "startUtc": booking["start_utc"],
            "endUtc": booking["end_utc"], "timezone": booking["timezone"], "quantity": booking["quantity"],
            "ruleVersion": booking["rule_version"],
        }

    @staticmethod
    def _freeze_facility_offer(conn: Any, caller: CallerContext, offer_id: str, now: datetime) -> dict[str, Any]:
        offer = conn.execute("""
            SELECT o.*, f.enabled, f.current_rule_version
            FROM facility_slot_offers o JOIN facilities f USING (facility_id)
            WHERE o.offer_id = ? AND o.owner_user_id = ?
        """, (offer_id, caller.user_id)).fetchone()
        if not offer:
            raise DomainError(404, "not_found_or_not_owned", "Slot offer not found.")
        if now >= datetime.fromisoformat(offer["expires_at"]):
            raise DomainError(
                410, "slot_offer_expired", "Slot offer expired.", next_action=NextAction.choose_another_slot,
            )
        if not offer["enabled"] or offer["rule_version"] != offer["current_rule_version"]:
            raise DomainError(409, "slot_conflict", "Facility is unavailable.", next_action=NextAction.choose_another_slot)
        return {
            "slotOfferId": offer_id, "facilityId": offer["facility_id"], "resourceId": offer["selected_resource_id"],
            "resourceIds": json.loads(offer["atomic_resource_ids_json"]), "startUtc": offer["start_utc"],
            "endUtc": offer["end_utc"], "timezone": offer["timezone"], "quantity": offer["quantity"],
            "ruleVersion": offer["rule_version"],
        }

    def check_agent_badge(self, caller: CallerContext, *, required: bool = False) -> None:
        if caller.actor_type != "agent" and not required:
            return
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

    def _next_income_registry(self, conn, user_id: str, now: datetime) -> int:
        legacy = self.settings.zrent_income_registry_index
        current = self.settings.zrent_wallet_income_registry_index
        if current == legacy:
            return current
        delivered = conn.execute(
            """SELECT 1 FROM wallet_credential_claims
               WHERE user_id = ? AND kind = 'income' AND registry_index = ? AND registry_subindex = 0
                 AND registration_verified_at IS NOT NULL AND wallet_saved_at IS NOT NULL
                 AND rejected_at IS NULL AND julianday(valid_until) > julianday(?) LIMIT 1""",
            (user_id, current, now.isoformat()),
        ).fetchone()
        if delivered:
            return current
        if not self.settings.zrent_public_demo_income_daily_limit or not wallet_issuer_configured(self.settings, "income"):
            return legacy
        # Existing legacy holders can keep using a credential previously verified for them.
        used_legacy = conn.execute(
            """SELECT 1 FROM requests WHERE user_id = ? AND action = 'income_precheck' AND proof_status = 'verified'
               AND json_extract(receipt_json, '$.registryIndex') = ? LIMIT 1""", (user_id, legacy),
        ).fetchone()
        return legacy if used_legacy else current

    def _income_policy(self, target: dict[str, Any]) -> dict[str, Any]:
        room_id = target.get("roomId")
        if not isinstance(room_id, str) or not room_id.strip():
            raise DomainError(422, "invalid_input", "income_precheck 必须提供有效的 roomId。")
        extra_keys = set(target.keys()) - {"roomId"}
        if extra_keys:
            raise DomainError(422, "invalid_input", f"包含未声明的 target 字段: {sorted(extra_keys)}")

        room = self.catalog.get_room(room_id)
        if not room:
            raise DomainError(404, "not_found_or_not_owned", f"房源 {room_id} 不在正式目录中。")

        registry_index, credential_type, statement = build_income_policy(
            room["minimumMonthlyIncome"],
            registry_index=self.settings.zrent_income_registry_index,
        )
        return {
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

    def _check_income_probing(self, conn: Any, caller: CallerContext, room_id: str, now_dt: datetime) -> None:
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

    def _find_operation(
        self, conn: Any, caller: CallerContext, action: str, operation_id: str, payload_hash: str,
    ) -> Any:
        row = conn.execute(
            "SELECT * FROM operations WHERE principal = ? AND action = ? AND operation_id = ?",
            (caller.principal, action, operation_id),
        ).fetchone()
        if row and (action in FACILITY_ACTIONS or action == FACILITY_PRESENTATION):
            request = conn.execute(
                "SELECT action FROM requests WHERE request_id = ? AND user_id = ?",
                (row["resource_id"], caller.user_id),
            ).fetchone()
            allowed = FACILITY_PROOF_ACTIONS if action == FACILITY_PRESENTATION else {action}
            if not request or request["action"] not in allowed:
                raise DomainError(404, "not_found_or_not_owned", "Request not found.")
        if row and row["payload_hash"] != payload_hash:
            raise DomainError(
                409,
                "idempotency_conflict",
                "相同的 Idempotency-Key 不能用于不同的业务参数。",
                next_action=NextAction.refresh_request,
            )
        return row

    def _record_request_operation(
        self, conn: Any, caller: CallerContext, action: str, operation_id: str,
        payload_hash: str, request_id: str, now_dt: datetime,
        *, result_json: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO operations (
                principal, action, operation_id, payload_hash,
                resource_kind, resource_id, status, created_at, result_json, updated_at
            ) VALUES (?, ?, ?, ?, 'request', ?, 'committed', ?, ?, ?)
            """,
            (caller.principal, action, operation_id, payload_hash, request_id,
             utc_text(now_dt) if result_json is not None else now_dt.isoformat(),
             result_json, utc_text(now_dt) if result_json is not None else None),
        )

    def _create_request_in_tx(
        self, conn: Any, caller: CallerContext, action: RequestAction, target: dict[str, Any],
        policy: dict[str, Any], now_dt: datetime, operation_id: str | None,
        *, latest_expiry: datetime | None = None,
    ) -> Any:
        now = now_dt.isoformat()
        deadline = now_dt + timedelta(seconds=self.settings.zrent_request_ttl_seconds)
        expires_at = utc_text(min(deadline, latest_expiry)) if latest_expiry else deadline.isoformat()
        request_id = f"req_{uuid.uuid4().hex[:16]}"
        proof = ProofStatus.not_required if action == RequestAction.facility_cancel else ProofStatus.not_started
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
                request_id, caller.user_id, caller.conversation_id, caller.agent_profile_id, action.value,
                json.dumps(target, ensure_ascii=False),
                json.dumps(policy, ensure_ascii=False),
                proof.value,
                BusinessStatus.awaiting_confirmation.value,
                CalendarSyncStatus.not_applicable.value,
                WaitReason.waiting_user.value,
                NextAction.open_confirm_card.value,
                expires_at, now, now,
            ),
        )
        write_audit_event(
            conn,
            trace_id=caller.trace_id or uuid.uuid4().hex[:12],
            actor_type=caller.actor_type,
            event_type="request.draft_created",
            outcome="ok",
            request_id=request_id,
            operation_id=operation_id,
            rule_version=policy["ruleVersion"],
            metadata={
                **({"roomId": policy.get("roomId")} if action not in FACILITY_ACTIONS else {}),
                "action": action.value,
                "version": 1,
                "proofStatus": proof.value,
                "businessStatus": BusinessStatus.awaiting_confirmation.value,
                "waitReason": WaitReason.waiting_user.value,
                "nextAction": NextAction.open_confirm_card.value,
                "agentProfileId": caller.agent_profile_id,
                "conversationId": caller.conversation_id,
            },
        )
        return conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()

    # ---------- Residence Policies and Review Drafts ----------

    def _residence_bindings(
        self, conn: Any, user_id: str, policy: dict[str, Any], now_dt: datetime,
    ) -> list[ResidenceBinding]:
        if (
            policy.get("registryIndex") is None
            or policy["registryIndex"] != self.settings.zrent_residence_registry_index
            or policy.get("registrySubindex") != self.settings.zrent_residence_registry_subindex
            or policy.get("network") != "testnet"
            or policy["network"] != self.settings.zrent_concordium_network
        ):
            return []

        rows = conn.execute(
            """
            SELECT l.room_id, l.starts_at, l.ends_at, o.confirmed_at, r.valid_until,
                   s.holder_key_hash, s.building_id, i.issue_id, o.occupancy_id, o.revoked_at,
                   o.version, i.status, r.transaction_hash, r.registry_index, r.registry_subindex,
                   s.registration_verified_at
            FROM leases l
            JOIN occupancies o USING (lease_id)
            JOIN credential_issues i USING (occupancy_id)
            JOIN credential_issue_receipts r USING (issue_id)
            JOIN credential_issuance_submissions s
              ON s.issue_id = r.issue_id AND s.transaction_hash = r.transaction_hash
                 AND s.registry_index = r.registry_index AND s.registry_subindex = r.registry_subindex
            WHERE l.user_id = ? AND l.property_id = ? AND l.status = 'active'
              AND o.confirmed_at IS NOT NULL AND i.holder_ref = l.holder_ref
              AND i.status = 'issued' AND s.status = 'issued'
              AND r.registry_index = ? AND r.registry_subindex = ?
            """,
            (user_id, self.catalog.community["id"], policy["registryIndex"], policy["registrySubindex"]),
        ).fetchall()
        bindings = []
        for row in rows:
            room = self.catalog.get_room(row["room_id"])
            valid_until = min(_parse_iso(row["valid_until"]), _parse_iso(row["ends_at"]))
            if (
                room and room["buildingId"] == row["building_id"]
                and max(_parse_iso(row["starts_at"]), _parse_iso(row["confirmed_at"])) <= now_dt < valid_until
                and (policy["scope"] not in FACILITY_PROOF_ACTIONS or row["revoked_at"] is None)
            ):
                bindings.append(ResidenceBinding(
                    row["building_id"], row["holder_key_hash"], valid_until, row["issue_id"], row["occupancy_id"],
                    ResidenceIssue(
                        issue_id=row["issue_id"], occupancy_id=row["occupancy_id"], occupancy_version=row["version"],
                        registry_index=row["registry_index"], registry_subindex=row["registry_subindex"],
                        valid_until=_parse_iso(row["valid_until"]), status=row["status"], revoked_at=row["revoked_at"],
                        transaction_hash=row["transaction_hash"], holder_key_hash=row["holder_key_hash"],
                        registration_verified=row["registration_verified_at"] is not None,
                    ),
                ))
        return bindings

    def _facility_residence_statuses(
        self, user_id: str, policy: dict[str, Any], *, holder_key_hash: str | None = None,
    ) -> dict[ResidenceIssue, ResidenceStatus]:
        now = self.facility_clock()
        with self.db.read() as conn:
            bindings = self._residence_bindings(conn, user_id, policy, now)
        return {
            binding.issue: self.residence_status.read(binding.issue, now=now)
            for binding in bindings if holder_key_hash is None or binding.holder_key_hash == holder_key_hash
        }

    def _require_residence(
        self, conn: Any, caller: CallerContext, policy: dict[str, Any], now_dt: datetime,
        *, statuses: dict[ResidenceIssue, ResidenceStatus] | None = None,
    ) -> list[ResidenceBinding]:
        bindings = self._residence_bindings(conn, caller.user_id, policy, now_dt)
        if policy["scope"] in FACILITY_PROOF_ACTIONS:
            if statuses is None:
                statuses = {b.issue: self.residence_status.read(b.issue, now=now_dt) for b in bindings}
            observed = [(b, statuses.get(b.issue)) for b in bindings]
            bindings = [b for b, status in observed if status is not None and status.permits_use()]
            if not bindings and any(status is None or status.unavailable() for _, status in observed):
                raise DomainError(
                    503, "registry_unavailable", "暂时无法核验测试网登记状态。请稍后在此页面重试。",
                    retryable=True, next_action=NextAction.wait_service,
                )
        if not bindings:
            raise DomainError(
                422, "residence_required", "请确认当前租约、物业入住以及钱包 Residence 凭证签发均有效。",
                next_action=(NextAction.none if policy["scope"] in FACILITY_PROOF_ACTIONS
                             else NextAction.wait_property),
            )
        return bindings

    def _residence_policy(
        self, conn: Any, caller: CallerContext, action: RequestAction, target: dict[str, Any], now_dt: datetime,
    ) -> dict[str, Any]:
        registry_index = self.settings.zrent_residence_registry_index
        if registry_index is None or self.settings.zrent_concordium_network != "testnet":
            raise DomainError(
                503, "issuer_unavailable", "尚未配置可用的测试网 Residence 签发登记。",
                retryable=True, next_action=NextAction.wait_service,
            )
        policy = {
            "ruleVersion": RULE_VERSION,
            "scope": action.value,
            "registryIndex": registry_index,
            "registrySubindex": self.settings.zrent_residence_registry_subindex,
            "credentialType": RESIDENCE_CREDENTIAL_TYPE,
            "network": self.settings.zrent_concordium_network,
        }
        bindings = self._require_residence(conn, caller, policy, now_dt)
        if action == RequestAction.parking_general:
            zone = target.get("zoneId")
            if zone is None:
                zones = set().union(*(self.catalog.zones_by_building[b.building_id] for b in bindings))
                if len(zones) != 1:
                    raise DomainError(422, "invalid_input", "无法唯一确定停车区，请在 target 中明确指定 zoneId。")
                zone = zones.pop()
            buildings = self.catalog.buildings_by_zone.get(zone)
            if not buildings:
                raise DomainError(422, "invalid_input", "正式目录中没有该停车区的适用楼栋。")
            policy["zoneId"] = zone
        else:
            buildings = self.catalog.community_buildings
            policy.update(target)
            policy["communityId"] = self.catalog.community["id"]
        policy["statement"] = build_residence_statement(buildings)
        return policy

    def _get_review_draft(self, conn: Any, caller: CallerContext, draft_id: str) -> Any:
        draft = conn.execute(
            "SELECT * FROM review_drafts WHERE draft_id = ? AND user_id = ?", (draft_id, caller.user_id)
        ).fetchone()
        if not draft:
            raise DomainError(404, "not_found_or_not_owned", "评价草稿不存在或无权访问。")
        return draft

    def _check_review_version(self, draft: Any, version: int | None, request_id: str | None = None) -> None:
        if draft["version"] != version or (request_id is not None and draft["request_id"] != request_id):
            raise DomainError(
                409, "stale_version", "评价草稿版本已变化，请刷新并确认当前正文和标签。",
                next_action=NextAction.refresh_request,
            )

    def _review_draft_result(self, draft: Any) -> ReviewDraftResult:
        return ReviewDraftResult(
            draftId=draft["draft_id"], draftVersion=draft["version"],
            requestId=draft["request_id"], bodyPreview=draft["body"],
        )

    def _check_community(self, community_id: str) -> None:
        if community_id != self.catalog.community["id"]:
            raise DomainError(404, "not_found_or_not_owned", "社区不存在。")

    def create_review_draft(
        self, *, caller: CallerContext, body: ReviewDraftCreateBody, operation_id: str | None = None,
    ) -> tuple[int, ReviewDraftResult]:
        self.check_agent_badge(caller)
        self._check_community(body.communityId)
        if body.draftId is not None:
            change = ReviewDraftUpdateBody(expectedVersion=body.expectedVersion, body=body.body, tags=body.tags)
            return self._save_review_draft(caller, change, body.draftId, operation_id)
        return self._save_review_draft(caller, body, None, operation_id)

    def update_review_draft(
        self, *, caller: CallerContext, draft_id: str, body: ReviewDraftUpdateBody, operation_id: str | None = None,
    ) -> ReviewDraftResult:
        if caller.actor_type != "renter":
            raise DomainError(403, "permission_denied", "更新评价草稿需要租客身份。")
        return self._save_review_draft(caller, body, draft_id, operation_id)[1]

    def _save_review_draft(
        self, caller: CallerContext, body: ReviewDraftCreateBody | ReviewDraftUpdateBody,
        draft_id: str | None, operation_id: str | None,
    ) -> tuple[int, ReviewDraftResult]:
        action = "review_draft_create" if draft_id is None else "review_draft_update"
        content_hash = _canonical_hash({"draftId": draft_id, **body.model_dump(mode="json", exclude_none=True)})
        tags_json = json.dumps([tag.value for tag in body.tags])
        with self.db.write_transaction() as conn:
            if operation_id:
                existing = self._find_operation(conn, caller, action, operation_id, content_hash)
                if existing:
                    request_id = existing["resource_id"]
                    target = conn.execute(
                        "SELECT target_json FROM requests WHERE request_id = ?", (request_id,),
                    ).fetchone()
                    original = json.loads(target["target_json"])
                    draft = self._get_review_draft(conn, caller, original["draftId"])
                    self._check_review_version(draft, original["draftVersion"], request_id)
                    return 200, self._review_draft_result(draft)

            now_dt = _utc_now()
            now = now_dt.isoformat()
            if draft_id is None:
                draft_id = f"drf_{uuid.uuid4().hex[:16]}"
                previous = None
                version = 1
            else:
                previous = self._get_review_draft(conn, caller, draft_id)
                self._check_review_version(previous, body.expectedVersion)
                if previous["body"] == body.body and previous["tags_json"] == tags_json:
                    if operation_id:
                        self._record_request_operation(
                            conn, caller, action, operation_id, content_hash, previous["request_id"], now_dt,
                        )
                    return 200, self._review_draft_result(previous)
                version = previous["version"] + 1

            target = {"draftId": draft_id, "draftVersion": version}
            policy = self._residence_policy(conn, caller, RequestAction.resident_review, target, now_dt)
            row = self._create_request_in_tx(
                conn, caller, RequestAction.resident_review, target, policy, now_dt, operation_id,
            )
            request_id = row["request_id"]
            if previous is None:
                conn.execute(
                    """
                    INSERT INTO review_drafts (draft_id, user_id, community_id, body, tags_json, version, request_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (draft_id, caller.user_id, policy["communityId"], body.body, tags_json, version, request_id),
                )
            else:
                conn.execute(
                    "UPDATE review_drafts SET body = ?, tags_json = ?, version = ?, request_id = ? WHERE draft_id = ?",
                    (body.body, tags_json, version, request_id, draft_id),
                )
                self._invalidate_review_request(conn, previous["request_id"], now)
            if operation_id:
                self._record_request_operation(conn, caller, action, operation_id, content_hash, request_id, now_dt)
            draft = self._get_review_draft(conn, caller, draft_id)
            return (201 if previous is None else 200), self._review_draft_result(draft)

    def _invalidate_review_request(self, conn: Any, request_id: str, now: str) -> None:
        updated = conn.execute(
            """
            UPDATE requests
            SET version = version + 1, proof_status = 'expired', business_status = 'stale_version',
                wait_reason = 'none', next_action = 'refresh_request', updated_at = ?
            WHERE request_id = ? AND business_status IN ('awaiting_confirmation', 'awaiting_proof', 'processing')
            """,
            (now, request_id),
        )
        if updated.rowcount:
            conn.execute(
                """
                UPDATE proof_requests
                SET consumed_at = ?, attempt_id = NULL, attempt_lease_until = NULL
                WHERE request_id = ? AND consumed_at IS NULL
                """,
                (now, request_id),
            )

    def list_public_reviews(self, *, community_id: str, cursor: int | None, limit: int) -> PublicReviewList:
        self._check_community(community_id)
        params = (community_id,) if cursor is None else (community_id, cursor)
        cursor_clause = "" if cursor is None else " AND publication_seq < ?"
        with self.db.read() as conn:
            rows = conn.execute(
                f"""
                SELECT publication_seq, body, tags_json, verified_at, valid_until
                FROM reviews
                WHERE community_id = ?{cursor_clause}
                ORDER BY publication_seq DESC
                LIMIT ?
                """,
                (*params, limit + 1),
            ).fetchall()
        now = _utc_now()
        items = [
            PublicReview(
                body=row["body"], tags=json.loads(row["tags_json"]),
                verifiedAt=row["verified_at"], validUntil=row["valid_until"],
                historical=_parse_iso(row["valid_until"]) <= now,
            )
            for row in rows[:limit]
        ]
        next_cursor = str(rows[limit - 1]["publication_seq"]) if len(rows) > limit else None
        return PublicReviewList(items=items, nextCursor=next_cursor)

    # ---------- Consent & Challenge Creation (Renter Only) ----------

    @staticmethod
    def _owned_wallet_request(conn: Any, caller: CallerContext, request_id: str) -> Any:
        req = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
        if not req or req["user_id"] != caller.user_id:
            raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")
        return req

    def _check_facility_wallet_enabled(self) -> None:
        if not self.settings.zrent_enable_facilities:
            raise DomainError(422, "unsupported_action", "社区设施功能当前未启用。")

    def _check_facility_origin(self, caller: CallerContext, req: Any) -> None:
        if req["conversation_id"] is not None:
            origin = CallerContext("agent", caller.user_id, caller.principal, req["agent_profile_id"])
            self.check_agent_badge(origin)

    def _check_facility_issuer(self, policy: dict[str, Any]) -> None:
        if (
            policy.get("registryIndex") is None or policy["network"] != "testnet"
            or policy["registryIndex"] != self.settings.zrent_residence_registry_index
            or policy["registrySubindex"] != self.settings.zrent_residence_registry_subindex
            or policy["network"] != self.settings.zrent_concordium_network
        ):
            raise DomainError(
                503, "issuer_unavailable", "尚未配置可用的测试网 Residence 签发登记。",
                retryable=True, next_action=NextAction.wait_service,
            )

    @contextmanager
    def _wallet_write(self, caller: CallerContext, request_id: str, facility: bool):
        try:
            with self.db.write_transaction() as conn:
                yield conn
        except DomainError as exc:
            if facility and exc.status_code == 410:
                # Persist expiry after rolling back the rejected write.
                self.get_request(caller=caller, request_id=request_id)
            raise
        except CapacityConsistencyError:
            if not facility:
                raise
            raise DomainError(
                503, "operation_outcome_unknown", "Facility availability could not be reconciled.",
                next_action=NextAction.check_operation,
            ) from None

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

        payload_hash = _canonical_hash(
            {
                "requestId": request_id,
                "expectedVersion": expected_version,
                "confirmedContentVersion": confirmed_content_version,
            }
        )

        statuses: dict[ResidenceIssue, ResidenceStatus] = {}
        with self.db.read() as conn:
            request = self._owned_wallet_request(conn, caller, request_id)
            facility = request["action"] in FACILITY_ACTIONS
            if facility:
                if not operation_id.strip() or len(operation_id) > 128:
                    raise DomainError(422, "invalid_input", "Invalid Idempotency-Key.")
                if not self._find_operation(conn, caller, "consent", operation_id, payload_hash):
                    if request["action"] != RequestAction.facility_cancel:
                        self._check_facility_wallet_enabled()
                    self._check_facility_origin(caller, request)
                    if request["action"] in FACILITY_PROOF_ACTIONS:
                        statuses = self._facility_residence_statuses(
                            caller.user_id, json.loads(request["policy_snapshot_json"]),
                        )

        with self._wallet_write(caller, request_id, facility) as conn:
            now_dt = self.facility_clock() if facility else _utc_now()
            now = utc_text(now_dt) if facility else now_dt.isoformat()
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
                if facility and existing_op["result_json"]:
                    original = RequestEnvelope.model_validate_json(existing_op["result_json"])
                    return (409 if original.businessStatus == BusinessStatus.stale_version else 200), original
                return 200, self._to_request_envelope(req_row, conn)

            req_row = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not req_row or req_row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")

            _check_request_not_superseded(req_row)
            action = RequestAction(req_row["action"])
            booking_change = action in FACILITY_BOOKING_CHANGES
            awaiting_confirmation = req_row["business_status"] == BusinessStatus.awaiting_confirmation
            old_booking = None
            if booking_change and awaiting_confirmation:
                old_booking = self._current_facility_booking(conn, req_row, now_dt)
            if booking_change and not awaiting_confirmation and req_row["business_status"] != BusinessStatus.expired:
                raise _stale_facility_booking()
            # An old booking that has already started takes precedence over the coincident draft expiry.
            stale_booking = booking_change and awaiting_confirmation and old_booking is None
            if not stale_booking and _parse_iso(req_row["expires_at"]) <= now_dt:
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
            if facility:
                if confirmed_content_version is not None:
                    raise DomainError(422, "invalid_input", "设施确认不接受 confirmedContentVersion。")
                if stale_booking or action == RequestAction.facility_cancel:
                    envelope = self._finish_facility_change_consent(
                        conn, caller, req_row, policy, old_booking, operation_id, payload_hash, now_dt,
                    )
                    return (409 if stale_booking else 200), envelope
                self._check_facility_issuer(policy)
            if req_row["action"] != RequestAction.income_precheck.value:
                self._require_residence(conn, caller, policy, now_dt, statuses=statuses)
            if req_row["action"] == RequestAction.resident_review.value:
                draft = self._get_review_draft(conn, caller, policy["draftId"])
                self._check_review_version(draft, policy["draftVersion"], request_id)
                if confirmed_content_version != policy["draftVersion"]:
                    raise DomainError(
                        409, "stale_version", "请确认评价草稿当前正文版本并提供 confirmedContentVersion。",
                        next_action=NextAction.open_confirm_card,
                    )
            challenge = secrets.token_hex(32)
            ttl = self.settings.zrent_challenge_ttl_seconds
            # 设施挑战的 TTL 配置只会更紧、不会放宽规格上限。
            # 改约草稿将 expires_at 截断至新旧开场中的较早时刻，故此处也受旧预约开场剩余时间限制。
            challenge_expires_dt = min(
                now_dt + timedelta(seconds=min(600, ttl) if facility else ttl),
                _parse_iso(req_row["expires_at"]),
            )
            challenge_expires_at = utc_text(challenge_expires_dt) if facility else challenge_expires_dt.isoformat()
            consent_id = f"cns_{uuid.uuid4().hex[:16]}"
            proof_req_id = f"prf_{uuid.uuid4().hex[:16]}"
            new_version = req_row["version"] + 1
            target_digest, binding_digest = (
                _facility_digests(req_row, policy, consent_id, expected_version, challenge)
                if facility else (None, None)
            )

            conn.execute(
                """
                INSERT INTO consents (
                    consent_id, request_id, user_id, purpose,
                    target_version, content_version, confirmed_at, expires_at, target_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    target_digest,
                ),
            )
            conn.execute(
                """
                INSERT INTO proof_requests (
                    proof_request_id, request_id, challenge, registry_index, registry_subindex,
                    credential_type, statement_json, network,
                    expires_at, consumed_at, created_at, binding_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    proof_req_id,
                    request_id,
                    challenge,
                    policy["registryIndex"],
                    policy.get("registrySubindex", 0),
                    policy["credentialType"],
                    json.dumps(policy["statement"], ensure_ascii=False),
                    policy["network"],
                    challenge_expires_at,
                    now,
                    binding_digest,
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
                    **({"roomId": policy.get("roomId")} if not facility else {}),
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
            envelope = self._to_request_envelope(updated, conn)
            self._record_request_operation(
                conn, caller, "consent", operation_id, payload_hash, request_id, now_dt,
                result_json=envelope.model_dump_json() if facility else None,
            )
            return 200, envelope

    def _current_facility_booking(self, conn: Any, req: Any, now: datetime) -> Any:
        target = json.loads(req["target_json"])
        booking = self._facility_booking_row(conn, target["bookingId"])
        if (
            booking and booking["user_id"] == req["user_id"] and booking["status"] == "confirmed"
            and booking["version"] == target["expectedVersion"] and now < _parse_iso(booking["start_utc"])
        ):
            return booking
        return None

    def _finish_facility_change_consent(
        self, conn: Any, caller: CallerContext, req: Any, policy: dict[str, Any], booking: Any,
        operation_id: str, payload_hash: str, now: datetime,
    ) -> RequestEnvelope:
        stamp = utc_text(now)
        request_id = req["request_id"]
        if booking is None:
            business, wait, next_action = BusinessStatus.stale_version, WaitReason.waiting_user, NextAction.refresh_request
            calendar = CalendarSyncStatus.not_applicable
            event, outcome = "request.consent_rejected", "stale_version"
        else:
            target_digest = _canonical_hash({"action": req["action"], "target": json.loads(req["target_json"])})
            conn.execute("""
                INSERT INTO consents (
                    consent_id, request_id, user_id, purpose, target_version,
                    confirmed_at, expires_at, target_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (f"cns_{uuid.uuid4().hex[:16]}", request_id, caller.user_id, req["action"], req["version"],
                  stamp, req["expires_at"], target_digest))
            self._close_facility_booking(conn, booking, "cancelled", request_id, stamp)
            business, wait, next_action = BusinessStatus.completed, WaitReason.none, NextAction.none
            calendar = CalendarSyncStatus(calendar_sync_status(conn, request_id=request_id))
            event, outcome = "booking.cancelled", "ok"
        conn.execute("""
            UPDATE requests SET version = version + 1, business_status = ?,
                calendar_sync_status = ?, wait_reason = ?, next_action = ?, updated_at = ?
            WHERE request_id = ?
        """, (business.value, calendar.value, wait.value, next_action.value, stamp, request_id))
        write_audit_event(
            conn, trace_id=caller.trace_id or uuid.uuid4().hex[:12], actor_type="renter",
            event_type=event, outcome=outcome, request_id=request_id, operation_id=operation_id,
            rule_version=policy["ruleVersion"], created_at=stamp,
            metadata={
                "action": req["action"], "version": req["version"] + 1, "ruleVersion": policy["ruleVersion"],
                "proofStatus": req["proof_status"], "businessStatus": business.value,
            },
        )
        updated = self._owned_wallet_request(conn, caller, request_id)
        envelope = self._to_request_envelope(updated, conn)
        self._record_request_operation(
            conn, caller, "consent", operation_id, payload_hash, request_id, now,
            result_json=envelope.model_dump_json(),
        )
        return envelope

    # ---------- Read-only Proof Request (Renter Only, Never Regenerates) ----------

    def get_proof_request(self, *, caller: CallerContext, request_id: str) -> dict[str, Any]:
        if caller.actor_type != "renter":
            raise DomainError(
                403,
                "permission_denied",
                "挑战与证明条件只能由已认证前端页面直接读取，禁止返回模型。",
                next_action=NextAction.open_wallet,
            )

        with self.db.read() as conn:
            req_row = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not req_row or req_row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")

            _require_proof_action(req_row)
            facility = req_row["action"] in FACILITY_ACTIONS
            now_dt = self.facility_clock() if facility else _utc_now()
            if facility:
                self._check_facility_wallet_enabled()
            _check_request_not_superseded(req_row)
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

            result = {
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
            if req_row["action"] != RequestAction.income_precheck.value:
                policy = json.loads(req_row["policy_snapshot_json"])
                if facility:
                    policy = self._check_facility_proof_binding(conn, req_row, pr, now_dt)
                    self._check_facility_issuer(policy)
                    self._check_facility_origin(caller, req_row)
                self._require_residence(conn, caller, policy, now_dt)
                result["registrySubindex"] = pr["registry_subindex"]
            return result

    # ---------- Two-Layer Presentation Verification (Renter Direct Bypass Only) ----------

    @staticmethod
    def _check_facility_proof_binding(conn: Any, req: Any, pr: Any, now: datetime) -> dict[str, Any]:
        consent = conn.execute("SELECT * FROM consents WHERE request_id = ?", (req["request_id"],)).fetchone()
        policy = json.loads(req["policy_snapshot_json"])
        if consent and _parse_iso(consent["expires_at"]) <= now:
            _check_proof_request_expiry(req["business_status"], consent["expires_at"], now)
        if (
            consent and consent["user_id"] == req["user_id"] and consent["purpose"] == req["action"]
            and consent["content_version"] is None and consent["target_version"] < req["version"]
            and _parse_iso(consent["expires_at"]) <= _parse_iso(pr["expires_at"]) <= _parse_iso(req["expires_at"])
            and policy.get("scope") == req["action"]
            and policy.get("ruleVersion") == json.loads(req["target_json"])["ruleVersion"]
            and {key: policy.get(key) for key in CREDENTIAL_POLICY_KEYS} == {
                "registryIndex": pr["registry_index"], "registrySubindex": pr["registry_subindex"],
                "credentialType": pr["credential_type"], "network": pr["network"],
                "statement": json.loads(pr["statement_json"]),
            }
        ):
            expected = _facility_digests(req, policy, consent["consent_id"], consent["target_version"], pr["challenge"])
            if expected == (consent["target_digest"], pr["binding_digest"]):
                return policy
        raise DomainError(
            409, "stale_version", "设施确认与证明绑定已失效，请刷新原申请。",
            next_action=NextAction.refresh_request,
        )

    @staticmethod
    def _start_facility_presentation(
        conn: Any, caller: CallerContext, request_id: str, operation_id: str,
        payload_hash: str, now: datetime,
    ) -> None:
        stamp = utc_text(now)
        conn.execute("""
            INSERT INTO operations (
                principal, action, operation_id, payload_hash, resource_kind, resource_id,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'request', ?, 'in_progress', ?, ?)
            ON CONFLICT (principal, action, operation_id) DO UPDATE
            SET status = 'in_progress', updated_at = excluded.updated_at, result_json = NULL
        """, (caller.principal, FACILITY_PRESENTATION, operation_id, payload_hash, request_id, stamp, stamp))

    @staticmethod
    def _settle_facility_presentation(
        conn: Any, caller: CallerContext, request_id: str, operation_id: str,
        now: datetime, envelope: RequestEnvelope | None = None,
    ) -> None:
        updated = conn.execute("""
            UPDATE operations SET status = ?, updated_at = ?, result_json = ?
            WHERE principal = ? AND action = ? AND operation_id = ?
              AND resource_kind = 'request' AND resource_id = ? AND status = 'in_progress'
        """, ("committed" if envelope is not None else "retryable", utc_text(now),
              envelope.model_dump_json() if envelope is not None else None,
              caller.principal, FACILITY_PRESENTATION, operation_id, request_id))
        if updated.rowcount != 1:
            raise RuntimeError("Facility presentation operation could not be settled.")

    def _facility_presentation_replay(
        self, conn: Any, caller: CallerContext, operation_id: str | None, payload_hash: str,
    ) -> RequestEnvelope | None:
        if operation_id is not None:
            op = self._find_operation(conn, caller, FACILITY_PRESENTATION, operation_id, payload_hash)
            if op and op["status"] == "committed":
                if not op["result_json"]:
                    raise DomainError(
                        503, "operation_outcome_unknown", "The saved verification result requires reconciliation.",
                        next_action=NextAction.check_operation,
                    )
                return RequestEnvelope.model_validate_json(op["result_json"])
        return None

    @staticmethod
    def _clear_facility_attempt(conn: Any, pr: Any, now: datetime, *, consume: bool = False) -> None:
        # Only the caller's current SQLite snapshot can retire its attempt.
        cleared = conn.execute("""
            UPDATE proof_requests SET attempt_id = NULL, attempt_lease_until = NULL,
                attempt_operation_id = NULL, attempt_request_version = NULL, consumed_at = ?
            WHERE request_id = ? AND attempt_id IS ? AND attempt_request_version IS ? AND consumed_at IS NULL
        """, (utc_text(now) if consume else None, pr["request_id"], pr["attempt_id"], pr["attempt_request_version"]))
        if cleared.rowcount != 1:
            raise RuntimeError("Facility proof attempt could not be cleared.")

    @staticmethod
    def _retire_facility_operation(conn: Any, pr: Any, now: datetime) -> None:
        if pr["attempt_operation_id"] is not None:
            conn.execute("""
                UPDATE operations SET status = 'retryable', updated_at = ?
                WHERE action = ? AND operation_id = ?
                  AND resource_id = ? AND status = 'in_progress'
            """, (utc_text(now), FACILITY_PRESENTATION, pr["attempt_operation_id"], pr["request_id"]))

    def submit_presentation(
        self,
        *,
        caller: CallerContext,
        request_id: str,
        outcome: str,
        presentation: dict[str, Any] | None,
        operation_id: str | None = None,
    ) -> tuple[int, RequestEnvelope]:
        if caller.actor_type != "renter":
            raise DomainError(
                403,
                "permission_denied",
                "原始 ZK 证明只能由前端直交验证后端，严禁经由 Agent 或模型中转。",
                next_action=NextAction.open_wallet,
            )

        statuses: dict[ResidenceIssue, ResidenceStatus] = {}
        with self.db.read() as conn:
            req = self._owned_wallet_request(conn, caller, request_id)
            _require_proof_action(req)
            facility = req["action"] in FACILITY_PROOF_ACTIONS
            if not facility:
                operation_id = None
            elif operation_id is not None:
                operation_id = operation_id.strip()
                if not operation_id or len(operation_id) > 128:
                    raise DomainError(422, "invalid_input", "Invalid Idempotency-Key.")
            payload_hash = _canonical_hash({
                "requestId": request_id, "outcome": outcome,
                "presentationContext": presentation.get("presentationContext") if presentation else None,
            }) if operation_id is not None else ""
            replay = self._facility_presentation_replay(conn, caller, operation_id, payload_hash)
            if replay is not None:
                return 200, replay
            if facility:
                self._check_facility_wallet_enabled()
                if outcome == "presentation":
                    self._check_facility_origin(caller, req)
                    if req["business_status"] in (BusinessStatus.awaiting_proof, BusinessStatus.processing):
                        statuses = self._facility_residence_statuses(
                            caller.user_id, json.loads(req["policy_snapshot_json"]),
                        )

        # Non-presentation wallet outcomes (proof_not_obtained / user_cancelled)
        if outcome in ("proof_not_obtained", "user_cancelled"):
            return 200, self._record_wallet_non_proof_outcome(
                caller=caller, request_id=request_id, outcome=outcome, facility=facility,
                operation_id=operation_id, payload_hash=payload_hash,
            )

        # Step 1 (Short TX): Claim single verification attempt lease & read challenge outside external HTTP call
        attempt_id = f"att_{uuid.uuid4().hex[:16]}"
        with self._wallet_write(caller, request_id, facility) as conn:
            now_dt = self.facility_clock() if facility else _utc_now()
            now = utc_text(now_dt) if facility else now_dt.isoformat()
            req_row = self._owned_wallet_request(conn, caller, request_id)
            replay = self._facility_presentation_replay(conn, caller, operation_id, payload_hash)
            if replay is not None:
                return 200, replay
            _check_request_not_superseded(req_row)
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
            policy = json.loads(req_row["policy_snapshot_json"])
            if facility:
                policy = self._check_facility_proof_binding(conn, req_row, pr, now_dt)

            if pr["attempt_lease_until"] and _parse_iso(pr["attempt_lease_until"]) > now_dt:
                if facility and operation_id is not None and pr["attempt_operation_id"] == operation_id:
                    return 202, self._to_request_envelope(req_row, conn)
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
            expected_subindex = pr["registry_subindex"]
            expected_cred_type = pr["credential_type"]
            expected_statement = json.loads(pr["statement_json"])
            expected_network = pr["network"]
            residence_request = req_row["action"] != RequestAction.income_precheck.value
            deadline = now_dt + timedelta(seconds=30)
            attempt_version = req_row["version"] + int(facility)
            if facility:
                self._check_facility_issuer(policy)
                deadline = min(deadline, _parse_iso(pr["expires_at"]))
            if residence_request:
                self._require_residence(conn, caller, policy, now_dt, statuses=statuses)
            if facility:
                self._retire_facility_operation(conn, pr, now_dt)
                if operation_id is not None:
                    self._start_facility_presentation(conn, caller, request_id, operation_id, payload_hash, now_dt)

            conn.execute(
                """
                UPDATE proof_requests
                SET attempt_id = ?, attempt_lease_until = ?, attempt_operation_id = ?, attempt_request_version = ?
                WHERE request_id = ?
                """,
                (attempt_id, utc_text(deadline) if facility else deadline.isoformat(),
                 operation_id, attempt_version if facility else None, request_id),
            )
            conn.execute(
                """
                UPDATE requests
                SET version = ?, proof_status = ?, business_status = ?, wait_reason = ?, next_action = ?, updated_at = ?
                WHERE request_id = ?
                """,
                (
                    attempt_version,
                    ProofStatus.verifying.value,
                    BusinessStatus.processing.value,
                    WaitReason.waiting_service.value,
                    (NextAction.refresh_request if facility else NextAction.wait_service).value,
                    now,
                    request_id,
                ),
            )

        # Step 2 (OUTSIDE SQLite lock): Layer 1 Crypto verification against Concordium verifier
        verifier_resp: dict[str, Any] | None = None
        failure_kind: str | None = None
        try:
            verifier = self.verifier
            if facility:
                remaining = (deadline - self.facility_clock()).total_seconds()
                if remaining <= 0:
                    raise VerifierUnavailableError("Facility verification deadline reached.")
                if type(verifier) is HttpConcordiumVerifier:
                    verifier = HttpConcordiumVerifier(verifier.endpoint, min(verifier.timeout_seconds, 20, remaining))
            verifier_resp = verifier.verify(presentation)
            if facility and not isinstance(verifier_resp, dict):
                failure_kind = "service_error"
        except VerifierUnavailableError:
            failure_kind = "service_error"
        except CryptoVerificationRejectedError:
            failure_kind = "verification_failed"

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
                    expected_registry_subindex=expected_subindex,
                )
            except BusinessVerificationError:
                failure_kind = "verification_failed"

        if facility and receipt_obj is not None and receipt_obj.holder_key_hash is not None:
            statuses = self._facility_residence_statuses(
                caller.user_id, policy, holder_key_hash=receipt_obj.holder_key_hash,
            )

        # Step 4 (Short TX): Commit receipt & consume challenge atomically (raw presentation discarded!)
        with self._wallet_write(caller, request_id, facility) as conn:
            finish_dt = self.facility_clock() if facility else _utc_now()
            finish_now = finish_dt.isoformat()
            pr_now = conn.execute(
                "SELECT * FROM proof_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            req_now = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if (
                req_now is None or req_now["user_id"] != caller.user_id
                or pr_now is None or pr_now["attempt_id"] != attempt_id
                or pr_now["consumed_at"] is not None
            ):
                raise DomainError(
                    409,
                    "stale_version",
                    "验证尝试已失效或挑战已被消费，请刷新原申请。",
                    next_action=NextAction.refresh_request,
                )

            residence = None
            if residence_request:
                _check_request_not_superseded(req_now)
                check_time = finish_dt
                if req_now["action"] == RequestAction.facility_reschedule and receipt_obj is not None:
                    old_start = _parse_iso(json.loads(req_now["target_json"])["oldSlot"]["startUtc"])
                    # A valid in-flight proof may settle the old booking's cutoff as stale. All CAS
                    # checks still apply, and independent TTL/lease expiry takes precedence.
                    if (
                        finish_dt >= old_start and deadline == old_start
                        and _parse_iso(pr_now["expires_at"]) == old_start
                    ):
                        check_time = old_start - timedelta(milliseconds=1)
                _check_proof_request_expiry(req_now["business_status"], pr_now["expires_at"], check_time)
                if (
                    pr_now["challenge"] != expected_challenge
                    or not pr_now["attempt_lease_until"]
                    or _parse_iso(pr_now["attempt_lease_until"]) <= check_time
                ):
                    raise DomainError(
                        409, "stale_version", "验证尝试已过期或失效，请重试原申请。",
                        retryable=True, next_action=NextAction.open_wallet,
                    )
                if facility:
                    bound_policy = self._check_facility_proof_binding(conn, req_now, pr_now, check_time)
                    if (
                        req_now["version"] != attempt_version or pr_now["attempt_request_version"] != attempt_version
                        or pr_now["attempt_operation_id"] != operation_id or bound_policy != policy
                        or any(pr_now[key] != pr[key] for key in ("proof_request_id", "binding_digest", "expires_at"))
                        or _parse_iso(pr_now["attempt_lease_until"]) != _parse_iso(utc_text(deadline))
                        or req_now["business_status"] != BusinessStatus.processing.value
                    ):
                        raise DomainError(409, "stale_version", "验证尝试已失效。", next_action=NextAction.refresh_request)
                    if operation_id is not None:
                        op = self._find_operation(conn, caller, FACILITY_PRESENTATION, operation_id, payload_hash)
                        if not op or op["status"] != "in_progress" or op["resource_id"] != request_id:
                            raise DomainError(
                                409, "stale_version", "验证操作已失效。", next_action=NextAction.refresh_request,
                            )
                if receipt_obj is not None:
                    matches = [
                        binding for binding in self._residence_bindings(conn, caller.user_id, policy, finish_dt)
                        if binding.holder_key_hash == receipt_obj.holder_key_hash
                        and binding.building_id in expected_statement["set"]
                    ]
                    if len(matches) != 1:
                        failure_kind = "verification_failed"
                    elif not facility:
                        residence = matches[0]
                    else:
                        status = statuses.get(matches[0].issue)
                        if status and status.permits_use():
                            residence = matches[0]
                        elif status is None or status.status == "unknown" or not status.is_current():
                            failure_kind = "service_error"
                        else:
                            failure_kind = "verification_failed"

            if facility:
                envelope = self._finalize_facility_proof(
                    conn, caller, req_now, pr_now, policy, residence, failure_kind, operation_id, finish_dt,
                )
                if failure_kind != "service_error":
                    return 200, envelope

            new_version = req_now["version"] + 1
            if not facility and failure_kind == "service_error":
                # Keep challenge unconsumed so renter can retry while TTL valid
                conn.execute(
                    "UPDATE proof_requests SET attempt_id = NULL, attempt_lease_until = NULL WHERE request_id = ?",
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
            elif not facility and (failure_kind == "verification_failed" or receipt_obj is None):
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
                return 200, self._to_request_envelope(updated, conn)

            elif not facility:
                # Verified! Atomically consume challenge & write minimal receipt (NO raw proof)
                published = req_now["action"] == RequestAction.resident_review.value
                business_status = BusinessStatus.published if published else BusinessStatus.completed
                next_action = NextAction.none if residence_request else NextAction.wait_property
                if published:
                    self._publish_review(conn, caller, request_id, policy, residence.valid_until, finish_dt)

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
                        business_status.value,
                        WaitReason.none.value,
                        next_action.value,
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
                        "businessStatus": business_status.value,
                        "waitReason": WaitReason.none.value,
                        "nextAction": next_action.value,
                        "blockHash": receipt_obj.block_hash,
                    },
                )
                updated = conn.execute(
                    "SELECT * FROM requests WHERE request_id = ?", (request_id,)
                ).fetchone()
                return 200, self._to_request_envelope(updated, conn)

        # Commit the released attempt and retryable request state before sending the error.
        raise DomainError(
            503,
            "verifier_unavailable",
            "Concordium 验证服务暂不可用，原申请已保留，请稍后核对或重试。",
            retryable=True,
            next_action=NextAction.wait_service,
        )

    def _finalize_facility_proof(
        self, conn: Any, caller: CallerContext, req: Any, pr: Any, policy: dict[str, Any],
        residence: ResidenceBinding | None, failure: str | None, operation_id: str | None, now: datetime,
    ) -> RequestEnvelope:
        stamp = utc_text(now)
        request_id = req["request_id"]
        rule_version = policy["ruleVersion"]
        receipt = None
        calendar = CalendarSyncStatus.not_applicable
        error_code = None
        if failure == "service_error":
            proof, business = ProofStatus.service_error, BusinessStatus.awaiting_proof
            wait, next_action = WaitReason.waiting_service, NextAction.wait_service
            event, error_code = "request.verification_service_error", "verifier_unavailable"
        elif residence is None:
            proof, business = ProofStatus.verification_failed, BusinessStatus.failed
            wait, next_action = WaitReason.waiting_user, NextAction.start_new_request
            event, error_code = "request.verification_failed", "verification_failed"
        else:
            proof = ProofStatus.verified
            if residence.issue.registration_verified:
                self._record_residence_association(conn, residence.issue, caller.user_id, stamp)
            receipt = {
                "receiptId": f"rcpt_{uuid.uuid4().hex[:16]}",
                "result": "verified", "ruleVersion": rule_version, "verifiedAt": stamp,
                **{key: policy[key] for key in CREDENTIAL_POLICY_KEYS if key != "statement"},
            }
            reschedule = req["action"] == RequestAction.facility_reschedule
            business = (
                self._reschedule_facility_booking(conn, req, residence, now) if reschedule
                else self._allocate_facility_booking(conn, req, residence, now)
            )
            if business == BusinessStatus.confirmed:
                calendar = CalendarSyncStatus(calendar_sync_status(conn, request_id=request_id))
                wait, next_action = WaitReason.none, NextAction.none
                event = "booking.rescheduled" if reschedule else "booking.confirmed"
            else:
                wait = WaitReason.waiting_user
                next_action = (NextAction.refresh_request if business == BusinessStatus.stale_version
                               else NextAction.choose_another_slot)
                event, error_code = "request.proof_finalized", business.value

        self._clear_facility_attempt(conn, pr, now, consume=failure != "service_error")
        conn.execute("""
            UPDATE requests SET version = version + 1, proof_status = ?, business_status = ?,
                calendar_sync_status = ?, wait_reason = ?, next_action = ?, receipt_json = ?, updated_at = ?
            WHERE request_id = ?
        """, (proof.value, business.value, calendar.value, wait.value, next_action.value,
              json.dumps(receipt) if receipt else None, stamp, request_id))
        write_audit_event(
            conn, trace_id=caller.trace_id or uuid.uuid4().hex[:12], actor_type="renter",
            event_type=event, outcome="failed" if proof == ProofStatus.verification_failed else proof.value,
            request_id=request_id, operation_id=operation_id, rule_version=rule_version,
            metadata={
                "action": req["action"], "version": req["version"] + 1, "ruleVersion": rule_version,
                "proofStatus": proof.value, "businessStatus": business.value,
                **({"errorCode": error_code} if error_code is not None else {}),
            },
            created_at=stamp,
        )
        updated = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
        envelope = self._to_request_envelope(updated, conn)
        if operation_id is not None:
            self._settle_facility_presentation(
                conn, caller, request_id, operation_id, now, envelope if failure != "service_error" else None,
            )
        return envelope

    def _allocate_facility_booking(
        self, conn: Any, req: Any, residence: ResidenceBinding, now: datetime,
    ) -> BusinessStatus:
        return self._commit_facility_slot_changes(conn, req, residence, now, old=None)

    def _reschedule_facility_booking(
        self, conn: Any, req: Any, residence: ResidenceBinding, now: datetime,
    ) -> BusinessStatus:
        old = self._current_facility_booking(conn, req, now)
        if old is None:
            return BusinessStatus.stale_version
        return self._commit_facility_slot_changes(conn, req, residence, now, old=old)

    def _available_facility_resource(
        self, conn: Any, target: dict[str, Any], now: datetime,
    ) -> dict[str, sqlite3.Row] | None:
        facility_id = target["facilityId"]
        rule_version = target["ruleVersion"]
        rule = conn.execute("""
            SELECT f.enabled, f.current_rule_version, r.opening_windows_json, r.allowed_durations_json
            FROM facilities f JOIN facility_rule_versions r
              ON r.facility_id = f.facility_id AND r.rule_version = f.current_rule_version
            WHERE f.facility_id = ?
        """, (facility_id,)).fetchone()
        if not rule or not rule["enabled"] or rule["current_rule_version"] != rule_version:
            return None
        selected_id = target["resourceId"]
        atomic_ids = target["resourceIds"]
        resource_ids = json.dumps(sorted({selected_id, *atomic_ids}))
        rows = conn.execute("""
            SELECT resource_id, kind, capacity, enabled, calendar_id FROM facility_resources
            WHERE facility_id = ? AND resource_id IN (SELECT value FROM json_each(?))
            ORDER BY resource_id
        """, (facility_id, resource_ids)).fetchall()
        resources = {row["resource_id"]: row for row in rows}
        if selected_id not in resources or not all(
            resource_id in resources and resources[resource_id]["enabled"]
            for resource_id in (selected_id, *atomic_ids)
        ):
            return None
        if resources[selected_id]["kind"] == "composite":
            members = conn.execute("""
                SELECT member_id FROM facility_resource_members
                WHERE facility_id = ? AND composite_id = ? ORDER BY member_id
            """, (facility_id, selected_id)).fetchall()
            if (len(members) != 2 or [member["member_id"] for member in members] != sorted(atomic_ids)
                    or any(resources[member]["kind"] != "exclusive" for member in atomic_ids)):
                return None
        elif atomic_ids != [selected_id]:
            return None

        calendars = [
            self.facility_queries.calendar_map.get(resource_id, resources[resource_id]["calendar_id"])
            for resource_id in atomic_ids if not self.facility_queries.is_site_resource(resource_id)
        ]
        if not all(calendars) or len(set(calendars)) != len(calendars):
            return None

        start, end = map(_parse_iso, (target["startUtc"], target["endUtc"]))
        duration = (end - start) // timedelta(minutes=1)
        if duration not in json.loads(rule["allowed_durations_json"]):
            return None
        windows = [(int(w["startLocal"][:2]), int(w["endLocal"][:2]))
                   for w in json.loads(rule["opening_windows_json"])]
        if next(iter_open_intervals(start, end, duration, now=now, opening_windows=windows), None) != (start, end):
            return None
        if conn.execute("""
            SELECT 1 FROM facility_blackouts
            WHERE facility_id = ? AND status = 'active' AND start_utc < ? AND end_utc > ?
              AND (resource_id IS NULL OR resource_id IN (SELECT value FROM json_each(?)))
        """, (facility_id, target["endUtc"], target["startUtc"], resource_ids)).fetchone():
            return None
        return {resource_id: resources[resource_id] for resource_id in atomic_ids}

    @staticmethod
    def _facility_slot_keys(slot: dict[str, Any], ids: list[str]) -> set[tuple[str, str]]:
        start, end = map(_parse_iso, (slot["startUtc"], slot["endUtc"]))
        return {(key, utc_text(start + i * HOUR)) for key in ids for i in range((end - start) // HOUR)}

    def _commit_facility_slot_changes(
        self, conn: Any, req: Any, residence: ResidenceBinding, now: datetime, *, old: Any,
    ) -> BusinessStatus:
        target = json.loads(req["target_json"])
        resources = self._available_facility_resource(conn, target, now)
        if resources is None:
            return BusinessStatus.slot_conflict
        user_id, facility_id = req["user_id"], target["facilityId"]
        request_id, rule_version = req["request_id"], target["ruleVersion"]
        old_id = old["booking_id"] if old else None
        new_keys = self._facility_slot_keys(target, target["resourceIds"])
        new_users = self._facility_slot_keys(target, [facility_id])
        old_keys, old_users = set(), set()
        if old:
            old_slot = self._facility_booking_snapshot(old)
            old_keys = self._facility_slot_keys(old_slot, old_slot["resourceIds"])
            old_users = self._facility_slot_keys(old_slot, [old["facility_id"]])
        common, added, released = _facility_slot_delta(old_keys, new_keys)
        common_users, added_users, released_users = _facility_slot_delta(old_users, new_users)
        stamp = utc_text(now)
        booking_id = "bk_" + uuid.uuid4().hex
        conn.execute("SAVEPOINT facility_booking_alloc")
        try:
            inserted = conn.execute("""
                INSERT INTO facility_bookings (
                    booking_id, request_id, user_id, facility_id, selected_resource_id, atomic_resource_ids_json,
                    start_utc, end_utc, timezone, status, quantity, version, rule_version, supersedes_booking_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', 1, 1, ?, ?, ?, ?)
                ON CONFLICT (supersedes_booking_id) DO NOTHING
            """, (booking_id, request_id, user_id, facility_id, target["resourceId"],
                  json.dumps(target["resourceIds"]), target["startUtc"], target["endUtc"],
                  target["timezone"], rule_version, old_id, stamp, stamp))
            if inserted.rowcount != 1:
                conn.execute("RELEASE SAVEPOINT facility_booking_alloc")
                return BusinessStatus.stale_version

            for owner_facility, hour in added_users:
                claimed = conn.execute("""
                    INSERT INTO facility_booking_user_slots (user_id, facility_id, slot_start_utc, booking_id)
                    VALUES (?, ?, ?, ?) ON CONFLICT (user_id, facility_id, slot_start_utc) DO NOTHING
                """, (user_id, owner_facility, hour, booking_id))
                if claimed.rowcount != 1:
                    raise CapacityConflict
            for resource_id, hour in added:
                resource = resources[resource_id]
                if resource["kind"] == "exclusive":
                    ensure_facility_slot(conn, resource_id, hour)
                    allocation = conn.execute("""
                        INSERT INTO facility_exclusive_allocations (resource_id, slot_start_utc, booking_id)
                        VALUES (?, ?, ?) ON CONFLICT (resource_id, slot_start_utc) DO NOTHING
                    """, (resource_id, hour, booking_id))
                    if allocation.rowcount != 1:
                        raise CapacityConflict
                else:
                    claim_capacity_slot(
                        conn, resource_id=resource_id, slot_start_utc=hour, booking_id=booking_id,
                        capacity=resource["capacity"], current_rule_version=rule_version,
                        frozen_rule_version=rule_version,
                    )
            for owner_facility, hour in common_users:
                moved = conn.execute("""
                    UPDATE facility_booking_user_slots SET booking_id = ?
                    WHERE user_id = ? AND facility_id = ? AND slot_start_utc = ? AND booking_id = ?
                """, (booking_id, user_id, owner_facility, hour, old_id))
                self._require_facility_allocation(moved)
            for owner_facility, hour in released_users:
                removed = conn.execute("""
                    DELETE FROM facility_booking_user_slots
                    WHERE user_id = ? AND facility_id = ? AND slot_start_utc = ? AND booking_id = ?
                """, (user_id, owner_facility, hour, old_id))
                self._require_facility_allocation(removed)

            for resource_id, hour in common:
                table = ("facility_exclusive_allocations" if resources[resource_id]["kind"] == "exclusive"
                         else "facility_capacity_allocations")
                moved = conn.execute(f"""
                    UPDATE {table} SET booking_id = ?
                    WHERE resource_id = ? AND slot_start_utc = ? AND booking_id = ?
                """, (booking_id, resource_id, hour, old_id))
                self._require_facility_allocation(moved)
            for resource_id, hour in released:
                self._release_facility_key(conn, old_id, resource_id, hour)

            conn.execute("""
                INSERT INTO facility_booking_residence_links (booking_id, issue_id, occupancy_id, established_at)
                VALUES (?, ?, ?, ?)
            """, (booking_id, residence.issue_id, residence.occupancy_id, stamp))
            if old:
                self._change_facility_booking_status(conn, old, "superseded", stamp)
            for resource_id, hour in sorted(old_keys | new_keys):
                key = (resource_id, hour)
                bookings = []
                if key in new_keys:
                    bookings.append((booking_id, 1))
                if key in old_keys:
                    bookings.append((old_id, old["version"] + 1))
                if not self.facility_queries.is_site_resource(resource_id):
                    queue_projection(conn, resource_id, hour, stamp, request_id=request_id, bookings=bookings)
        except CapacityConflict:
            conn.execute("ROLLBACK TO SAVEPOINT facility_booking_alloc")
            conn.execute("RELEASE SAVEPOINT facility_booking_alloc")
            return BusinessStatus.slot_conflict
        conn.execute("RELEASE SAVEPOINT facility_booking_alloc")
        return BusinessStatus.confirmed

    @staticmethod
    def _require_facility_allocation(cursor: Any) -> None:
        if cursor.rowcount != 1:
            raise CapacityConsistencyError("Expected active facility allocation is missing.")

    def _release_facility_key(self, conn: Any, booking_id: str, resource_id: str, hour: str) -> None:
        removed = conn.execute("""
            DELETE FROM facility_exclusive_allocations
            WHERE resource_id = ? AND slot_start_utc = ? AND booking_id = ?
        """, (resource_id, hour, booking_id))
        if removed.rowcount == 0:
            release_capacity_slot(conn, resource_id=resource_id, slot_start_utc=hour, booking_id=booking_id)

    def _invalidate_facility_entry_challenges(self, conn: Any, booking_id: str, version: int, stamp: str) -> None:
        conn.execute("""
            UPDATE facility_entry_challenges SET invalidated_at = ?
            WHERE booking_id = ? AND booking_version = ? AND consumed_at IS NULL AND invalidated_at IS NULL
        """, (stamp, booking_id, version))

    def _change_facility_booking_status(self, conn: Any, booking: Any, status: BookingStatus, stamp: str) -> None:
        changed = conn.execute("""
            UPDATE facility_bookings SET status = ?, version = version + 1, updated_at = ?
            WHERE booking_id = ? AND version = ? AND status = 'confirmed'
        """, (status, stamp, booking["booking_id"], booking["version"]))
        self._require_facility_allocation(changed)
        self._invalidate_facility_entry_challenges(conn, booking["booking_id"], booking["version"], stamp)

    def _close_facility_booking(self, conn: Any, booking: Any, status: BookingStatus, request_id: str, stamp: str) -> None:
        booking_id = booking["booking_id"]
        self._change_facility_booking_status(conn, booking, status, stamp)
        keys = conn.execute("""
            SELECT resource_id, slot_start_utc FROM facility_exclusive_allocations WHERE booking_id = ?
            UNION
            SELECT resource_id, slot_start_utc FROM facility_capacity_allocations WHERE booking_id = ?
            ORDER BY resource_id, slot_start_utc
        """, (booking_id, booking_id)).fetchall()
        for resource_id, hour in keys:
            self._release_facility_key(conn, booking_id, resource_id, hour)
            if not self.facility_queries.is_site_resource(resource_id):
                queue_projection(
                    conn, resource_id, hour, stamp, request_id=request_id,
                    bookings=((booking_id, booking["version"] + 1),),
                )
        conn.execute("DELETE FROM facility_booking_user_slots WHERE booking_id = ?", (booking_id,))

    def _publish_review(
        self, conn: Any, caller: CallerContext, request_id: str, policy: dict[str, Any],
        valid_until: datetime, now_dt: datetime,
    ) -> None:
        draft = self._get_review_draft(conn, caller, policy["draftId"])
        self._check_review_version(draft, policy["draftVersion"], request_id)
        consent = conn.execute(
            """
            SELECT content_version, expires_at FROM consents
            WHERE request_id = ? AND user_id = ? AND purpose = 'resident_review'
            """,
            (request_id, caller.user_id),
        ).fetchone()
        if not consent or consent["content_version"] != draft["version"] or _parse_iso(consent["expires_at"]) <= now_dt:
            raise DomainError(
                409, "stale_version", "评价授权已失效，请刷新当前申请。",
                next_action=NextAction.refresh_request,
            )
        conn.execute(
            """
            INSERT INTO reviews (
                request_id, draft_id, draft_version, community_id, body, tags_json, verified_at, valid_until
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id, draft["draft_id"], draft["version"], draft["community_id"], draft["body"],
                draft["tags_json"], now_dt.isoformat(), valid_until.isoformat(),
            ),
        )

    def _record_wallet_non_proof_outcome(
        self,
        *,
        caller: CallerContext,
        request_id: str,
        outcome: str,
        facility: bool,
        operation_id: str | None,
        payload_hash: str,
    ) -> RequestEnvelope:
        with self._wallet_write(caller, request_id, facility) as conn:
            now_dt = self.facility_clock() if facility else _utc_now()
            now = utc_text(now_dt) if facility else now_dt.isoformat()
            req_row = self._owned_wallet_request(conn, caller, request_id)
            replay = self._facility_presentation_replay(conn, caller, operation_id, payload_hash)
            if replay is not None:
                return replay
            _check_request_not_superseded(req_row)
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
            is_income = req_row["action"] == RequestAction.income_precheck.value
            if not is_income and pr["attempt_lease_until"] and _parse_iso(pr["attempt_lease_until"]) > now_dt:
                raise DomainError(
                    409, "verification_in_progress", "当前申请正在核验中，请等待核验结果。",
                    retryable=True, next_action=NextAction.refresh_request,
                )

            policy = json.loads(req_row["policy_snapshot_json"])
            if facility:
                policy = self._check_facility_proof_binding(conn, req_row, pr, now_dt)
                self._retire_facility_operation(conn, pr, now_dt)
                self._clear_facility_attempt(conn, pr, now_dt, consume=outcome == "proof_not_obtained")
                if operation_id is not None:
                    self._start_facility_presentation(conn, caller, request_id, operation_id, payload_hash, now_dt)
            new_version = req_row["version"] + 1
            if outcome == "proof_not_obtained":
                proof_status = ProofStatus.proof_not_obtained
                business_status = BusinessStatus.failed if facility else BusinessStatus.completed
                wait_reason = WaitReason.waiting_user if facility else WaitReason.none
                next_action = NextAction.choose_another_room if is_income else NextAction.start_new_request
                if not facility:
                    conn.execute("UPDATE proof_requests SET consumed_at = ? WHERE request_id = ?", (now, request_id))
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
                operation_id=operation_id,
                rule_version=policy.get("ruleVersion"),
                metadata={
                    **({"roomId": policy.get("roomId")} if not facility else {}),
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
            envelope = self._to_request_envelope(updated, conn)
            if operation_id is not None:
                self._settle_facility_presentation(conn, caller, request_id, operation_id, now_dt, envelope)
            return envelope

    # ---------- Safe Read & Multi-select Listing ----------

    def sweep_completed_facility_bookings(self, now: datetime | None = None) -> list[str]:
        cutoff = utc_text(self.facility_clock() if now is None else now)
        with self.db.read() as conn:
            due = [row["booking_id"] for row in conn.execute("""
                SELECT booking_id FROM facility_bookings WHERE status = 'confirmed' AND end_utc <= ?
                ORDER BY end_utc, booking_id
            """, (cutoff,))]
        completed = []
        for booking_id in due:
            try:
                with self.db.write_transaction() as conn:
                    booking = self._facility_booking_row(conn, booking_id)
                    if not booking or booking["status"] != "confirmed" or booking["end_utc"] > cutoff:
                        continue
                    request_id = booking["request_id"]
                    self._close_facility_booking(conn, booking, "completed", request_id, cutoff)
                    refresh_request_calendar(conn, request_id, cutoff)
                    write_audit_event(
                        conn, trace_id=uuid.uuid4().hex[:12], actor_type="system",
                        event_type="booking.completed", outcome="ok", request_id=request_id,
                        rule_version=booking["rule_version"], created_at=cutoff,
                        metadata={
                            "version": booking["version"] + 1, "businessStatus": "completed",
                            "ruleVersion": booking["rule_version"],
                        },
                    )
            except (CapacityConsistencyError, sqlite3.Error):
                logger.error("Facility completion could not be reconciled.")
                continue
            completed.append(booking_id)
        return completed

    def booking_schedule(self, caller: CallerContext, facility: str | None = None,
                         offset: int = 0, limit: int = 30) -> dict:
        now = utc_text(self.facility_clock())
        with self.db.read() as conn:
            conn.execute("BEGIN")
            rows = conn.execute("""
                SELECT b.* FROM facility_bookings b
                WHERE user_id = ? AND (? IS NULL OR facility_id = ?)
                  AND NOT EXISTS (SELECT 1 FROM hidden_booking_history h WHERE h.request_id = b.request_id)
                ORDER BY CASE WHEN status = 'confirmed' AND end_utc > ? THEN 0 ELSE 1 END,
                         CASE WHEN status = 'confirmed' AND end_utc > ? THEN start_utc END,
                         start_utc DESC, booking_id
                LIMIT ? OFFSET ?
                """, (caller.user_id, facility, facility, now, now, limit + 1, offset)).fetchall()
            items = []
            for row in rows[:limit]:
                state = row["status"]
                if state == "confirmed" and row["end_utc"] <= now:
                    state = "completed"
                items.append({
                    "bookingId": row["booking_id"], "requestId": row["request_id"], "bookingVersion": row["version"],
                    "status": state, "canCancel": state == "confirmed" and row["start_utc"] > now,
                    "calendarSyncStatus": calendar_sync_status(conn, booking=row),
                    "slot": self._facility_slot(self._facility_booking_snapshot(row)).model_dump(mode="json"),
                })
            return {"items": items, "nextOffset": offset + limit if len(rows) > limit else None}

    def hide_finished_facility_requests(self, caller: CallerContext, request_id: str | None) -> dict:
        if caller.actor_type != "renter":
            raise DomainError(403, "permission_denied", "Renter access required.")
        now = utc_text(self.facility_clock())
        with self.db.write_transaction() as conn:
            eligible = """
                SELECT r.request_id FROM requests r WHERE r.user_id=:user
                  AND r.action IN ('facility_booking','facility_cancel','facility_reschedule')
                  AND (:id IS NULL OR r.request_id=:id)
                  AND (r.business_status IN ('completed','confirmed','cancelled','slot_conflict','stale_version','expired','failed')
                    OR (r.business_status IN ('awaiting_confirmation','awaiting_proof') AND julianday(r.expires_at)<=julianday(:now)))
                  AND NOT EXISTS (SELECT 1 FROM facility_bookings b WHERE b.request_id=r.request_id
                                  AND b.status='confirmed' AND b.end_utc>:now)
            """
            params = {"user":caller.user_id, "id":request_id, "now":now}
            if request_id and not conn.execute(eligible, params).fetchone():
                raise DomainError(409, "request_not_removable", "Only your finished booking requests can be removed.")
            changed = conn.execute("INSERT OR IGNORE INTO hidden_booking_history(request_id) " + eligible, params)
            return {"removed":changed.rowcount}

    def hide_booking_history(self, caller: CallerContext, booking_id: str | None) -> dict:
        if caller.actor_type != "renter":
            raise DomainError(403, "permission_denied", "Renter access required.")
        now = utc_text(self.facility_clock())
        with self.db.write_transaction() as conn:
            if booking_id is not None:
                row = conn.execute("SELECT status, end_utc FROM facility_bookings WHERE booking_id=? AND user_id=?",
                                   (booking_id, caller.user_id)).fetchone()
                if row is None:
                    raise DomainError(404, "not_found_or_not_owned", "Booking not found.")
                if row["status"] == "confirmed" and row["end_utc"] > now:
                    raise DomainError(409, "booking_active", "Cancel the booking before removing its history.")
            changed = conn.execute("""
                INSERT OR IGNORE INTO hidden_booking_history (request_id)
                SELECT request_id FROM facility_bookings WHERE user_id=?
                  AND (? IS NULL OR booking_id=?) AND (status <> 'confirmed' OR end_utc <= ?)
                """, (caller.user_id, booking_id, booking_id, now))
            return {"removed": changed.rowcount}

    def get_facility_booking(self, *, caller: CallerContext | PropertyCaller, booking_id: str) -> BookingDetailResponse:
        now = self.facility_clock()
        check_entry = False
        with self.db.read() as conn:
            conn.execute("BEGIN")
            booking = conn.execute("""
                SELECT b.*, f.community_id, f.enabled FROM facility_bookings b
                JOIN facilities f USING (facility_id) WHERE b.booking_id = ?
            """, (booking_id,)).fetchone()
            property_view = isinstance(caller, PropertyCaller)
            if booking:
                permitted = (
                    booking["community_id"] == caller.property_id if property_view
                    else booking["user_id"] == caller.user_id
                )
                if not permitted:
                    booking = None
            if booking is None:
                raise DomainError(
                    404, "not_found_or_not_owned", "Booking not found.", headers={"Cache-Control": "no-store"},
                )
            start, end = map(_parse_iso, (booking["start_utc"], booking["end_utc"]))
            status = booking["status"]
            if status == "confirmed" and now >= end:
                status = "completed"
            data = BookingDetailResponse(
                bookingId=booking_id, bookingVersion=booking["version"], status=status,
                calendarSyncStatus=calendar_sync_status(conn, booking=booking),
                slot=self._facility_slot(self._facility_booking_snapshot(booking)),
            )
            if property_view:
                return data
            actions: list[BookingAction] = []
            data.requestId = booking["request_id"]
            data.allowedActions = actions
            if status == "confirmed":
                facilities_enabled = self.settings.zrent_enable_facilities and booking["enabled"]
                if now < start:
                    actions.append("prepare_cancel")
                    if facilities_enabled:
                        actions.append("prepare_reschedule")
                if (
                    facilities_enabled and self.settings.zrent_enable_site_access
                    and start - timedelta(minutes=10) <= now < end
                ):
                    entered = conn.execute("""
                        SELECT 1 FROM facility_entry_events WHERE booking_id = ? AND outcome = 'allowed'
                    """, (booking_id,)).fetchone()
                    check_entry = not entered
            elif status == "superseded":
                successor = conn.execute("""
                    SELECT booking_id FROM facility_bookings WHERE supersedes_booking_id = ? AND user_id = ?
                """, (booking_id, caller.user_id)).fetchone()
                if successor:
                    data.replacementBookingId = successor["booking_id"]
        if check_entry and self._facility_entry_residence_allowed(booking, now):
            actions.append("start_entry")
        return data

    def get_request(self, *, caller: CallerContext, request_id: str) -> RequestEnvelope:
        with self.db.write_transaction() as conn:
            req_row = conn.execute(
                """
                SELECT requests.*, proof_requests.expires_at AS proof_expires_at,
                    proof_requests.attempt_lease_until, consents.expires_at AS consent_expires_at
                FROM requests
                LEFT JOIN proof_requests USING (request_id)
                LEFT JOIN consents USING (request_id)
                WHERE requests.request_id = ?
                """,
                (request_id,),
            ).fetchone()
            if not req_row or req_row["user_id"] != caller.user_id:
                raise DomainError(404, "not_found_or_not_owned", "申请不存在或无权访问。")

            facility = req_row["action"] in FACILITY_ACTIONS
            now_dt = self.facility_clock() if facility else _utc_now()
            status = req_row["business_status"]
            waiting_for_proof = status == BusinessStatus.awaiting_proof.value or (
                req_row["action"] != RequestAction.income_precheck.value
                and status == BusinessStatus.processing.value
            )
            if status == BusinessStatus.awaiting_confirmation.value or waiting_for_proof:
                deadline = _parse_iso(req_row["expires_at"])
                proof_expires_at = req_row["proof_expires_at"]
                if waiting_for_proof and proof_expires_at is not None:
                    deadline = min(deadline, _parse_iso(proof_expires_at))
                if facility and req_row["consent_expires_at"] is not None:
                    deadline = min(deadline, _parse_iso(req_row["consent_expires_at"]))
                lease = req_row["attempt_lease_until"]
                expired = deadline <= now_dt
                lease_lapsed = facility and status == BusinessStatus.processing.value and lease and _parse_iso(lease) <= now_dt
                if facility and (expired or lease_lapsed):
                    pr = conn.execute("SELECT * FROM proof_requests WHERE request_id = ?", (request_id,)).fetchone()
                    if pr:
                        self._retire_facility_operation(conn, pr, now_dt)
                        self._clear_facility_attempt(conn, pr, now_dt)
                if expired:
                    self._mark_expired_in_tx(conn, req_row, utc_text(now_dt) if facility else now_dt.isoformat())
                elif lease_lapsed:
                    conn.execute("""
                        UPDATE requests SET version = version + 1, proof_status = 'service_error',
                            business_status = 'awaiting_proof', wait_reason = 'waiting_service',
                            next_action = 'wait_service', updated_at = ? WHERE request_id = ?
                    """, (utc_text(now_dt), request_id))
                if expired or lease_lapsed:
                    req_row = conn.execute(
                        "SELECT * FROM requests WHERE request_id = ?", (request_id,)
                    ).fetchone()

            return self._to_request_envelope(req_row, conn)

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

        clauses = ["requests.user_id = ?", "NOT EXISTS (SELECT 1 FROM hidden_booking_history h WHERE h.request_id = requests.request_id)"]
        params: list[Any] = [caller.user_id]
        if types:
            unique_types = list(dict.fromkeys(t.value for t in types))
            placeholders = ",".join("?" for _ in unique_types)
            clauses.append(f"action IN ({placeholders})")
            params.extend(unique_types)
        if from_ts:
            clauses.append("requests.created_at >= ?")
            params.append(from_ts)
        if to_ts:
            clauses.append("requests.created_at <= ?")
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
                SELECT requests.*, b.booking_id AS booking_ref, b.version AS booking_version
                FROM requests LEFT JOIN facility_bookings b USING (request_id)
                WHERE {where_sql}
                ORDER BY requests.updated_at DESC, requests.request_id DESC
                LIMIT ? OFFSET ?
                """,
                (*params, limit + 1, offset),
            ).fetchall()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        items = []
        for r in page_rows:
            policy = json.loads(r["policy_snapshot_json"])
            if r["action"] == RequestAction.parking_general.value:
                summary = f"{policy['zoneId']} 区普通停车"
            elif r["action"] == RequestAction.resident_review.value:
                summary = f"{policy['communityId']} 住户评价 · 第 {policy['draftVersion']} 版"
            elif r["action"] == RequestAction.facility_booking.value:
                summary = "设施预约"
            elif r["action"] == RequestAction.facility_cancel:
                summary = "取消设施预约"
            elif r["action"] == RequestAction.facility_reschedule:
                summary = "改约设施预约"
            else:
                summary = f"{policy.get('roomId', '')} {policy.get('roomName', '')}".strip() or r["action"]
            items.append(
                {
                    "requestId": r["request_id"],
                    "version": r["version"],
                    "action": r["action"],
                    "summary": summary,
                    "proofStatus": r["proof_status"],
                    "businessStatus": r["business_status"],
                    "waitReason": r["wait_reason"],
                    "nextAction": r["next_action"],
                    "updatedAt": r["updated_at"],
                    "cardRef": {"kind": "request", "id": r["request_id"]},
                }
            )
            if r["action"] == RequestAction.facility_booking:
                items[-1]["slot"] = self._facility_slot(json.loads(r["target_json"])).model_dump(mode="json")
            elif r["action"] in FACILITY_BOOKING_CHANGES:
                data = self._facility_request_data(r, r["booking_ref"], r["booking_version"])
                for key in ("oldBooking", "slot", "bookingId", "bookingVersion", "errorCode"):
                    if key in data:
                        items[-1][key] = data[key]
        next_cursor = (
            base64.urlsafe_b64encode(str(offset + len(page_rows)).encode("ascii")).decode("ascii")
            if has_more
            else None
        )
        return {"ok": True, "items": items, "nextCursor": next_cursor}

    # ---------- Property Occupancy and Tenant Residency ----------

    @staticmethod
    def _owned_occupancy(conn: sqlite3.Connection, caller: PropertyCaller, occupancy_id: str) -> sqlite3.Row:
        occupancy = conn.execute("""
            SELECT o.*, l.user_id FROM occupancies o JOIN leases l USING (lease_id)
            WHERE o.occupancy_id = ? AND l.property_id = ?
        """, (occupancy_id, caller.property_id)).fetchone()
        if occupancy is None:
            raise DomainError(404, "not_found_or_not_owned", "Occupancy not found.")
        return occupancy

    def revoke_occupancy(
        self, *, caller: PropertyCaller, occupancy_id: str, expected_version: int, operation_id: str,
    ) -> OccupancyRevocation:
        principal = f"property:{caller.property_id}"
        fingerprint = _canonical_hash({"occupancyId": occupancy_id, "expectedVersion": expected_version})
        with self.db.write_transaction() as conn:
            occupancy = self._owned_occupancy(conn, caller, occupancy_id)
            previous = conn.execute("""
                SELECT payload_hash, result_json FROM operations
                WHERE principal = ? AND action = 'occupancy_revoke' AND operation_id = ?
            """, (principal, operation_id)).fetchone()
            if previous:
                if previous["payload_hash"] != fingerprint:
                    raise DomainError(409, "idempotency_conflict", "Idempotency-Key already used for another revocation.")
                return OccupancyRevocation.model_validate_json(previous["result_json"])
            if occupancy["version"] != expected_version or occupancy["revoked_at"] is not None:
                raise DomainError(409, "stale_version", "Occupancy has changed.")
            if occupancy["confirmed_at"] is None:
                raise DomainError(409, "occupancy_not_confirmed", "Occupancy must be confirmed before revocation.")

            stamp = utc_text(self.facility_clock())
            version = expected_version + 1
            conn.execute("UPDATE occupancies SET revoked_at = ?, version = ? WHERE occupancy_id = ?",
                         (stamp, version, occupancy_id))
            conn.execute("UPDATE credential_issues SET status = 'revoked' WHERE occupancy_id = ?", (occupancy_id,))
            conn.execute("""
                UPDATE facility_entry_challenges SET invalidated_at = ?
                WHERE consumed_at IS NULL AND invalidated_at IS NULL AND booking_id IN (
                    SELECT booking_id FROM facility_booking_residence_links WHERE occupancy_id = ?
                )
            """, (stamp, occupancy_id))
            result = OccupancyRevocation(occupancyId=occupancy_id, version=version, revokedAt=stamp)
            conn.execute("""
                INSERT INTO operations (principal, action, operation_id, payload_hash, resource_kind,
                                        resource_id, status, created_at, updated_at, result_json)
                VALUES (?, 'occupancy_revoke', ?, ?, 'occupancy', ?, 'committed', ?, ?, ?)
            """, (principal, operation_id, fingerprint, occupancy_id, stamp, stamp, result.model_dump_json()))
            write_audit_event(
                conn, trace_id=f"trc_{uuid.uuid4().hex}", actor_type="property",
                event_type="property.occupancy_revoked", outcome="local_revoked",
                metadata={"version": version}, created_at=stamp,
            )
            return result

    def _booking_residence(
        self, conn: sqlite3.Connection, booking_id: str, user_id: str, now: datetime,
    ) -> ResidenceIssue | None:
        link = conn.execute("""
            SELECT binding.issue_id, binding.occupancy_id, r.policy_snapshot_json
            FROM facility_booking_residence_links binding JOIN facility_bookings b USING (booking_id)
            JOIN requests r ON r.request_id = b.request_id AND r.user_id = b.user_id
            WHERE b.booking_id = ? AND b.user_id = ?
              AND r.action IN ('facility_booking', 'facility_reschedule')
              AND r.proof_status = 'verified' AND r.receipt_json IS NOT NULL
        """, (booking_id, user_id)).fetchone()
        if link is None:
            return None
        policy = json.loads(link["policy_snapshot_json"])
        matches = [
            binding.issue for binding in self._residence_bindings(conn, user_id, policy, now)
            if binding.issue_id == link["issue_id"] and binding.occupancy_id == link["occupancy_id"]
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _record_residence_association(
        conn: sqlite3.Connection, issue: ResidenceIssue, user_id: str, stamp: str,
    ) -> None:
        conn.execute("""
            INSERT INTO facility_verified_residence_links (issue_id, occupancy_id, user_id, occupancy_version, validated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(issue_id) DO UPDATE SET
                occupancy_version = excluded.occupancy_version, validated_at = excluded.validated_at
            WHERE facility_verified_residence_links.occupancy_id = excluded.occupancy_id
              AND facility_verified_residence_links.user_id = excluded.user_id
              AND facility_verified_residence_links.occupancy_version <> excluded.occupancy_version
        """, (issue.issue_id, issue.occupancy_id, user_id, issue.occupancy_version, stamp))

    def verify_residence_holder(
        self, *, caller: PropertyCaller, occupancy_id: str, expected_version: int, booking_id: str,
    ) -> ResidenceAssociation:
        # The existing renter-only wallet flow already matches the verifier's DID
        # to the recorded holder hash. The booking is server-held evidence of that
        # match for this account; the property cannot provide a key or assert a match.
        now = self.facility_clock()
        with self.db.read() as conn:
            occupancy = self._owned_occupancy(conn, caller, occupancy_id)
            if occupancy["version"] != expected_version:
                raise DomainError(409, "stale_version", "Occupancy has changed.")
            user_id = occupancy["user_id"]
            issue = self._booking_residence(conn, booking_id, user_id, now)
        if issue is None or issue.occupancy_id != occupancy_id:
            raise DomainError(422, "residence_required", "Verified matching booking evidence is required.")
        status = self.residence_status.read(issue, now=now)
        with self.db.write_transaction() as conn:
            occupancy = self._owned_occupancy(conn, caller, occupancy_id)
            now = self.facility_clock()
            if (
                occupancy["version"] != expected_version or occupancy["user_id"] != user_id
                or self._booking_residence(conn, booking_id, user_id, now) != issue
            ):
                raise DomainError(409, "stale_version", "Residence association has changed.")
            if status.unavailable():
                raise DomainError(
                    503, "registry_unavailable", "暂时无法核验测试网登记状态。请稍后在此页面重试。",
                    retryable=True, next_action=NextAction.wait_service,
                )
            if not status.permits_use():
                raise DomainError(422, "residence_required", "Current Residence status could not be confirmed as active.")
            self._record_residence_association(conn, issue, user_id, utc_text(now))
            if not self._has_residence_association(conn, issue, user_id):
                raise DomainError(409, "stale_version", "Residence association does not match this occupancy.")
        return ResidenceAssociation(occupancyId=occupancy_id, version=expected_version)

    @staticmethod
    def _has_residence_association(conn: sqlite3.Connection, issue: ResidenceIssue, user_id: str) -> bool:
        return conn.execute("""
            SELECT 1 FROM facility_verified_residence_links
            WHERE issue_id = ? AND occupancy_id = ? AND user_id = ? AND occupancy_version = ?
        """, (issue.issue_id, issue.occupancy_id, user_id, issue.occupancy_version)).fetchone() is not None

    def _facility_entry_residence_allowed(self, booking: sqlite3.Row, now: datetime) -> bool:
        booking_id, user_id = booking["booking_id"], booking["user_id"]
        with self.db.read() as conn:
            conn.execute("BEGIN")
            issue = self._booking_residence(conn, booking_id, user_id, now)
            if issue is None or not self._has_residence_association(conn, issue, user_id):
                return False
        status = self.residence_status.read(issue, now=now)
        if not status.permits_use():
            return False
        with self.db.read() as conn:
            conn.execute("BEGIN")
            current = self._facility_booking_row(conn, booking_id)
            finish = self.facility_clock()
            return (
                current is not None and current["status"] == "confirmed"
                and current["version"] == booking["version"] and current["user_id"] == user_id
                and _parse_iso(current["start_utc"]) - timedelta(minutes=10) <= finish < _parse_iso(current["end_utc"])
                and not conn.execute("SELECT 1 FROM facility_entry_events WHERE booking_id = ?", (booking_id,)).fetchone()
                and self._booking_residence(conn, booking_id, user_id, finish) == issue
                and self._has_residence_association(conn, issue, user_id)
                and status.permits_use()
            )

    def lookup_occupancy_by_lease(self, *, caller: PropertyCaller, lease_id: str) -> OccupancyLookup:
        with self.db.read() as conn:
            occupancy = conn.execute(
                """
                SELECT occupancies.occupancy_id, occupancies.version, occupancies.confirmed_at
                FROM occupancies
                JOIN leases USING (lease_id)
                WHERE occupancies.lease_id = ? AND leases.property_id = ?
                """,
                (lease_id, caller.property_id),
            ).fetchone()
        if occupancy is None:
            raise DomainError(404, "not_found_or_not_owned", "入住记录不存在或无权访问。")
        return OccupancyLookup(
            occupancyId=occupancy["occupancy_id"],
            leaseId=lease_id,
            version=occupancy["version"],
            confirmedAt=occupancy["confirmed_at"],
        )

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
                SELECT occupancies.version, occupancies.confirmed_at, leases.lease_id, leases.room_id,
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

            if self.settings.zrent_enable_payments and not has_confirmed_payment(conn, occupancy["lease_id"]):
                raise DomainError(409, "payment_required", "该租约需先完成链上付款确认。")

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

    def self_issue_residency(self, *, caller: CallerContext) -> ResidencyStatus:
        if caller.actor_type != "renter":
            raise DomainError(401, "unauthenticated", "此操作需要租客身份。")

        action = "residency_self_issue"
        with self.db.write_transaction() as conn:
            now = _utc_now().isoformat()
            occupancy = self._current_renter_occupancy(conn, caller, now)
            if occupancy is None:
                raise DomainError(404, "not_found_or_not_owned", "入住记录不存在或无权访问。")

            occupancy_id = occupancy["occupancy_id"]
            version = occupancy["version"]
            operation_id = f"self-issue-{occupancy_id}"
            if not occupancy["lease_active"] or occupancy["revoked_at"] is not None:
                raise DomainError(409, "lease_not_active", "租约未生效或入住已失效。")
            previous = conn.execute("""
                SELECT payload_hash, json_extract(result_json, '$.expectedVersion') AS expected_version
                FROM operations WHERE principal = ? AND action = ? AND operation_id = ?
            """, (caller.principal, action, operation_id)).fetchone()
            if previous is not None:
                expected_version = previous["expected_version"]
                if expected_version is None:
                    expected_version = version - int(occupancy["confirmed_at"] is not None)
                payload_hash = _canonical_hash({"occupancyId": occupancy_id, "expectedVersion": expected_version})
                if previous["payload_hash"] != payload_hash:
                    raise DomainError(409, "idempotency_conflict", "入住确认与已保存的操作不一致。")
            if occupancy["issue_id"] is not None:
                return self._residency_snapshot(conn, occupancy, now)

            if self.settings.zrent_enable_payments and not has_confirmed_payment(conn, occupancy["lease_id"]):
                raise DomainError(409, "payment_required", "该租约需先完成链上付款确认。")

            confirmed = occupancy["confirmed_at"] is not None
            if not confirmed:
                conn.execute(
                    "UPDATE occupancies SET version = ?, confirmed_at = ? WHERE occupancy_id = ?",
                    (version + 1, now, occupancy_id),
                )
            conn.execute(
                """
                INSERT INTO credential_issues (issue_id, occupancy_id, holder_ref, status, created_at)
                VALUES (?, ?, ?, 'pending_issuance', ?)
                """,
                (f"issue_{uuid.uuid4().hex[:16]}", occupancy_id, occupancy["holder_ref"], now),
            )
            if previous is None:
                conn.execute(
                    """
                    INSERT INTO operations (principal, action, operation_id, payload_hash,
                                            resource_kind, resource_id, status, created_at, result_json)
                    VALUES (?, ?, ?, ?, 'occupancy', ?, 'committed', ?, ?)
                    """,
                    (caller.principal, action, operation_id,
                     _canonical_hash({"occupancyId": occupancy_id, "expectedVersion": version}),
                     occupancy_id, now, json.dumps({"expectedVersion": version})),
                )
            write_audit_event(
                conn,
                trace_id=caller.trace_id,
                actor_type="renter",
                event_type="renter.residency_issuance_recovered" if confirmed else "renter.residency_self_issued",
                outcome="pending_issuance",
                operation_id=operation_id,
                metadata={"roomId": occupancy["room_id"], "version": version if confirmed else version + 1},
            )
            return self._residency_snapshot(conn, self._current_renter_occupancy(conn, caller, now), now)

    def clear_own_history(self, *, caller: CallerContext) -> HistoryClearResult:
        if caller.actor_type != "renter":
            raise DomainError(401, "unauthenticated", "此操作需要租客身份。")

        owner = {"user_id": caller.user_id}
        deleted: dict[str, int] = {}
        lease_ids = "SELECT lease_id FROM leases WHERE user_id = :user_id"
        occupancy_ids = f"SELECT occupancy_id FROM occupancies WHERE lease_id IN ({lease_ids})"
        request_ids = "SELECT request_id FROM requests WHERE user_id = :user_id"
        try:
            with self.db.write_transaction() as conn:
                deleted.update(self._clear_own_facility_history(conn, owner, request_ids, occupancy_ids))
                payments = conn.execute(
                    "DELETE FROM payments WHERE user_id = :user_id RETURNING payment_id", owner,
                ).fetchall()
                deleted["payments"] = len(payments)

                for table in (
                    "credential_issuance_replacements", "credential_issuance_dispatches",
                    "credential_issuance_submissions", "credential_issue_receipts",
                ):
                    conn.execute(f"""
                        DELETE FROM {table} WHERE issue_id IN (
                            SELECT issue_id FROM credential_issues WHERE occupancy_id IN ({occupancy_ids})
                        )
                    """, owner)
                deleted["credentialIssues"] = conn.execute(
                    f"DELETE FROM credential_issues WHERE occupancy_id IN ({occupancy_ids})", owner,
                ).rowcount
                occupancies = conn.execute(
                    f"DELETE FROM occupancies WHERE lease_id IN ({lease_ids}) RETURNING occupancy_id", owner,
                ).fetchall()
                deleted["occupancies"] = len(occupancies)

                # Request operations must be cleared too so a reused key can create a fresh precheck.
                deleted["operations"] = conn.execute(f"""
                    DELETE FROM operations WHERE (resource_kind, resource_id) IN (
                        SELECT 'payment', value FROM json_each(:payments)
                        UNION ALL SELECT 'occupancy', value FROM json_each(:occupancies)
                        UNION ALL SELECT 'lease', lease_id FROM ({lease_ids})
                        UNION ALL SELECT 'request', request_id FROM ({request_ids})
                    )
                """, {
                    **owner,
                    "payments": json.dumps([row["payment_id"] for row in payments]),
                    "occupancies": json.dumps([row["occupancy_id"] for row in occupancies]),
                }).rowcount
                deleted["leases"] = conn.execute("DELETE FROM leases WHERE user_id = :user_id", owner).rowcount

                deleted["reviews"] = conn.execute(
                    f"DELETE FROM reviews WHERE request_id IN ({request_ids})", owner,
                ).rowcount
                deleted["reviewDrafts"] = conn.execute(
                    f"DELETE FROM review_drafts WHERE user_id = :user_id AND request_id IN ({request_ids})", owner,
                ).rowcount
                deleted["consents"] = conn.execute(
                    f"DELETE FROM consents WHERE user_id = :user_id AND request_id IN ({request_ids})", owner,
                ).rowcount
                deleted["proofRequests"] = conn.execute(
                    f"DELETE FROM proof_requests WHERE request_id IN ({request_ids})", owner,
                ).rowcount
                deleted["requests"] = conn.execute("DELETE FROM requests WHERE user_id = :user_id", owner).rowcount
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
                raise
            raise DomainError(409, "history_in_use", "租赁记录仍有关联业务，无法清空。") from exc

        return HistoryClearResult(deleted=deleted)

    def _clear_own_facility_history(
        self, conn: sqlite3.Connection, owner: dict[str, str], request_ids: str, occupancy_ids: str,
    ) -> dict[str, int]:
        booking_ids = (
            f"SELECT booking_id FROM facility_bookings WHERE user_id = :user_id AND request_id IN ({request_ids})"
        )
        issue_ids = f"SELECT issue_id FROM credential_issues WHERE occupancy_id IN ({occupancy_ids})"
        owned_residence = f"issue_id IN ({issue_ids}) AND occupancy_id IN ({occupancy_ids})"
        owned_booking = f"booking_id IN ({booking_ids})"
        owned_entry = f"user_id = :user_id AND {owned_booking} AND {owned_residence}"

        deleted = {
            "facilityEntryEvents": conn.execute(f"""
                DELETE FROM facility_entry_events WHERE {owned_booking} AND entry_challenge_id IN (
                    SELECT entry_challenge_id FROM facility_entry_challenges WHERE {owned_entry}
                )
            """, owner).rowcount,
            "facilityEntryChallenges": conn.execute(
                f"DELETE FROM facility_entry_challenges WHERE {owned_entry}", owner,
            ).rowcount,
            "facilityCalendarSyncLinks": conn.execute(f"""
                DELETE FROM facility_calendar_sync_links
                WHERE request_id IN ({request_ids}) AND {owned_booking}
            """, owner).rowcount,
            "facilityBookingResidenceLinks": conn.execute(f"""
                DELETE FROM facility_booking_residence_links WHERE {owned_booking} AND {owned_residence}
            """, owner).rowcount,
            "facilityVerifiedResidenceLinks": conn.execute(f"""
                DELETE FROM facility_verified_residence_links WHERE user_id = :user_id AND {owned_residence}
            """, owner).rowcount,
            "facilityBookingUserSlots": conn.execute(f"""
                DELETE FROM facility_booking_user_slots WHERE user_id = :user_id AND {owned_booking}
            """, owner).rowcount,
        }
        exclusive = conn.execute(f"""
            DELETE FROM facility_exclusive_allocations WHERE {owned_booking} RETURNING resource_id, slot_start_utc
        """, owner).fetchall()
        capacity = conn.execute(f"""
            SELECT resource_id, slot_start_utc, booking_id FROM facility_capacity_allocations WHERE {owned_booking}
        """, owner).fetchall()
        for resource_id, hour, booking_id in capacity:
            release_capacity_slot(conn, resource_id=resource_id, slot_start_utc=hour, booking_id=booking_id)
        deleted["facilityExclusiveAllocations"] = len(exclusive)
        deleted["facilityCapacityAllocations"] = len(capacity)

        # Delete all of the caller's bookings together to satisfy the self-reference on reschedules.
        deleted["facilityBookings"] = conn.execute(
            f"DELETE FROM facility_bookings WHERE user_id = :user_id AND request_id IN ({request_ids})", owner,
        ).rowcount
        if exclusive or capacity:
            # Reconcile shared availability without rewriting other renters' requests during the reset.
            stamp = utc_text(self.facility_clock())
            affected_slots = {(row["resource_id"], row["slot_start_utc"]) for row in exclusive + capacity}
            for resource_id, hour in sorted(affected_slots):
                if not self.facility_queries.is_site_resource(resource_id):
                    queue_projection(conn, resource_id, hour, stamp, refresh_requests=False)
        return deleted

    def _current_renter_occupancy(self, conn: sqlite3.Connection, caller: CallerContext, now: str) -> sqlite3.Row | None:
        return conn.execute("""
            SELECT o.occupancy_id, o.version, o.confirmed_at, o.revoked_at, l.lease_id, l.room_id, l.holder_ref,
                   (l.status = 'active' AND l.starts_at <= :now AND l.ends_at > :now) AS lease_active,
                   i.issue_id, i.status AS issue_status, r.issue_id AS receipt_id,
                   CASE WHEN :renter AND s.registration_verified_at IS NOT NULL THEN r.transaction_hash END AS registration_hash
            FROM leases l JOIN occupancies o USING (lease_id)
            LEFT JOIN credential_issues i USING (occupancy_id)
            LEFT JOIN credential_issue_receipts r ON r.issue_id = i.issue_id
            LEFT JOIN credential_issuance_submissions s
                ON s.issue_id = r.issue_id AND s.transaction_hash = r.transaction_hash AND s.status = 'issued'
            WHERE l.user_id = :user_id AND l.property_id = :property_id
            ORDER BY lease_active DESC, l.starts_at DESC, o.occupancy_id DESC LIMIT 1
        """, {"user_id": caller.user_id, "property_id": self.catalog.community["id"], "now": now,
              "renter": caller.actor_type == "renter"}).fetchone()

    def _residency_snapshot(self, conn: sqlite3.Connection, row: sqlite3.Row | None, now: str) -> ResidencyStatus:
        if row is None or not row["lease_active"] or row["confirmed_at"] is None:
            return ResidencyStatus()
        status = "revoked" if row["revoked_at"] is not None else row["issue_status"] or "not_started"
        residency = ResidencyStatus(occupancyStatus="confirmed", credentialStatus=status)
        if status == "issued" and self.settings.zrent_concordium_network == "testnet":
            residency.registrationExplorerUrl = testnet_transaction_url(row["registration_hash"])
        if status == "issued" and row["receipt_id"] is None:
            # Preserve the historic issue. An incomplete record must never queue another registration.
            residency.credentialStatus = "pending_issuance"
            residency.issuanceStage = "record_unverified"
            residency.issuerTrackingEnabled = self.settings.residence_issuer_tracking_enabled
        elif status == "pending_issuance":
            residency.issuerTrackingEnabled = self.settings.residence_issuer_tracking_enabled
            residency.issuanceStage = conn.execute("""
                SELECT CASE
                    WHEN EXISTS (SELECT 1 FROM credential_issuance_submissions WHERE issue_id = :id AND status = 'pending')
                        THEN 'awaiting_finality'
                    WHEN EXISTS (SELECT 1 FROM credential_issuance_submissions WHERE issue_id = :id AND status = 'rejected')
                        THEN 'registration_rejected'
                    WHEN EXISTS (SELECT 1 FROM credential_issuance_dispatches WHERE issue_id = :id
                                 AND (expires_at > :now OR signed_commitment_digest IS NOT NULL))
                        THEN 'issuer_claimed'
                    ELSE 'awaiting_issuer'
                END
            """, {"id": row["issue_id"], "now": now}).fetchone()[0]
        room = self.catalog.get_room(row["room_id"])
        if room is not None:
            residency.roomId = row["room_id"]
            residency.roomName = room["name"]
            residency.buildingId = room["buildingId"]
            residency.zoneId = room["zoneId"]
        return residency

    def get_residency_status(self, *, caller: CallerContext) -> ResidencyStatus:
        now = _utc_now().isoformat()
        with self.db.read() as conn:
            return self._residency_snapshot(conn, self._current_renter_occupancy(conn, caller, now), now)

    def current_rent_paid(self, caller: CallerContext) -> bool:
        if caller.actor_type != "renter":
            raise DomainError(403, "permission_denied", "Rent progress is available to the renter.")
        with self.db.read() as conn:
            occupancy = self._current_renter_occupancy(conn, caller, _utc_now().isoformat())
            return bool(occupancy and occupancy["lease_active"] and has_confirmed_payment(conn, occupancy["lease_id"]))

    # ---------- Internal Write-Unknown Reconciliation ----------

    def run_facility_draft(self, caller: CallerContext, run_id: str) -> tuple[bool, str | None]:
        with self.db.read() as conn:
            row = conn.execute("""
                SELECT draft.operation_id, c.agent_profile_id, c.runtime_session_id, c.conversation_id
                FROM facility_runtime_drafts draft
                JOIN conversation_runs runs USING (run_id)
                JOIN conversations c USING (conversation_id)
                WHERE run_id = ? AND runs.user_id = ? AND c.user_id = ?
                  AND c.status = 'active' AND draft.rejected = 0
            """, (run_id, caller.user_id, caller.user_id)).fetchone()
        if not row:
            return False, None
        agent = CallerContext(
            actor_type="agent", user_id=caller.user_id, conversation_id=row["conversation_id"],
            agent_profile_id=row["agent_profile_id"], runtime_session_id=row["runtime_session_id"],
            principal=f"agent:{row['agent_profile_id']}:user:{caller.user_id}",
        )
        action = next(
            (candidate for candidate in FACILITY_ACTIONS
             if _facility_draft_operation_id(run_id, candidate) == row["operation_id"]),
            None,
        )
        if action is None:
            return True, None
        operation = self.lookup_operation(caller=agent, operation_id=row["operation_id"], action=action)
        return True, operation["requestId"] if operation["status"] == "committed" else None

    def lookup_operation(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        action: RequestAction,
    ) -> dict[str, Any]:
        if caller.actor_type != "agent":
            raise DomainError(403, "permission_denied", "仅受控 Agent 运行时可调用内部操作核对接口。")

        facility = action in FACILITY_ACTIONS
        if facility:
            if not operation_id.strip() or len(operation_id) > 128:
                raise DomainError(422, "invalid_input", "Invalid operationId.")
            self.check_agent_badge(caller)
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
                    **({"requestId": None} if facility else {}),
                }
            if facility and not conn.execute("""
                SELECT 1 FROM requests WHERE request_id = ? AND user_id = ? AND action = ?
            """, (op["resource_id"], caller.user_id, action.value)).fetchone():
                raise DomainError(404, "not_found_or_not_owned", "Request not found.")
            return {
                "ok": True,
                "found": True,
                "operationId": operation_id,
                "action": action.value,
                "status": op["status"],
                "resourceKind": op["resource_kind"],
                "resourceId": op["resource_id"],
                "createdAt": op["created_at"],
                **({"requestId": op["resource_id"]} if facility else {}),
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
                (ProofStatus.not_required if req_row["action"] == RequestAction.facility_cancel
                 else ProofStatus.expired).value,
                BusinessStatus.expired.value,
                (WaitReason.waiting_user if req_row["action"] in FACILITY_ACTIONS
                 else WaitReason.none).value,
                NextAction.start_new_request.value,
                now,
                req_row["request_id"],
            ),
        )

    @staticmethod
    def _facility_slot(target: dict[str, Any]) -> FacilitySlot:
        return FacilitySlot(
            facilityId=target["facilityId"], resourceId=target["resourceId"], resourceIds=target["resourceIds"],
            startAt=new_york_text(datetime.fromisoformat(target["startUtc"])),
            endAt=new_york_text(datetime.fromisoformat(target["endUtc"])),
            timezone=target["timezone"], quantity=target["quantity"], ruleVersion=target["ruleVersion"],
        )

    def _facility_request_data(self, row: Any, booking_id: str | None, booking_version: int | None) -> dict[str, Any]:
        target = json.loads(row["target_json"])
        action, status = row["action"], row["business_status"]
        data = {
            "ruleVersion": target["ruleVersion"], "expiresAt": new_york_text(_parse_iso(row["expires_at"])),
        }
        if action != RequestAction.facility_cancel:
            data["slot"] = self._facility_slot(target).model_dump(mode="json")
        if action in FACILITY_BOOKING_CHANGES:
            old_version = target["expectedVersion"] + int(status in (BusinessStatus.completed, BusinessStatus.confirmed))
            data["oldBooking"] = {
                "bookingId": target["bookingId"], "bookingVersion": old_version,
                "slot": self._facility_slot(target["oldSlot"]).model_dump(mode="json"),
            }
            if action == RequestAction.facility_cancel and status == BusinessStatus.completed:
                booking_id, booking_version = target["bookingId"], old_version
        if row["receipt_json"]:
            data["verifiedAt"] = json.loads(row["receipt_json"])["verifiedAt"]
        if booking_id is not None:
            data.update(bookingId=booking_id, bookingVersion=booking_version)
        if status in (BusinessStatus.slot_conflict, BusinessStatus.stale_version):
            data["errorCode"] = status
        return data

    def _to_request_envelope(self, row: Any, conn: Any) -> RequestEnvelope:
        if row["action"] in FACILITY_ACTIONS:
            booking = conn.execute(
                "SELECT booking_id, version FROM facility_bookings WHERE request_id = ?", (row["request_id"],),
            ).fetchone()
            return RequestEnvelope(
                ok=True, contractVersion=FACILITY_CONTRACT_VERSION, requestId=row["request_id"],
                version=row["version"], action=RequestAction(row["action"]),
                proofStatus=ProofStatus(row["proof_status"]), businessStatus=BusinessStatus(row["business_status"]),
                calendarSyncStatus=CalendarSyncStatus(row["calendar_sync_status"]), waitReason=WaitReason(row["wait_reason"]),
                nextAction=NextAction(row["next_action"]), cardRef=CardRef(kind="request", id=row["request_id"]),
                verificationUrl=f"/verify/{row['request_id']}",
                data=self._facility_request_data(
                    row, booking["booking_id"] if booking else None, booking["version"] if booking else None,
                ),
            )
        policy = json.loads(row["policy_snapshot_json"])
        receipt = json.loads(row["receipt_json"]) if row["receipt_json"] else None
        if row["action"] == RequestAction.parking_general.value:
            data = {"zoneId": policy["zoneId"]}
        elif row["action"] == RequestAction.resident_review.value:
            data = {key: policy[key] for key in ("communityId", "draftId", "draftVersion")}
        else:
            data = {
                "roomId": policy.get("roomId"),
                "roomName": policy.get("roomName"),
                "registryIndex": policy["registryIndex"],
                "claimRegistryIndex": self.settings.zrent_wallet_income_registry_index,
                "monthlyRent": policy.get("monthlyRent"),
                "minimumMonthlyIncome": policy.get("minimumMonthlyIncome"),
                "currency": policy.get("currency", "USD"),
            }
            if data["registryIndex"] != data["claimRegistryIndex"]:
                data["canRestartWithClaimIssuer"] = (
                    self._next_income_registry(conn, row["user_id"], _utc_now()) == data["claimRegistryIndex"]
                )
        data.update(ruleVersion=policy.get("ruleVersion"), expiresAt=row["expires_at"])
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
