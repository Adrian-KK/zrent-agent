"""Run-bound, private execution of the facility read and draft tools."""
import asyncio
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from app.business.contracts import (
    FacilityBookingTarget, FacilityCancelTarget, FacilityRescheduleTarget, NextAction, RequestAction, StrictModel,
)
from app.business.facility_contracts import FacilityCatalogQuery, FacilitySlotQuery, facility_validation_message
from app.business.service import (
    CallerContext, DomainError, ZRentService, _canonical_hash, _facility_draft_operation_id, _parse_iso, _utc_now,
)


FacilityToolName = Literal[
    "list_facilities", "find_facility_slots", "create_facility_booking_request",
    "cancel_facility_booking", "reschedule_facility_booking",
]
OpaqueId = Annotated[str, Field(strict=True, min_length=1, max_length=128)]
READ_TOOLS = {"list_facilities": FacilityCatalogQuery, "find_facility_slots": FacilitySlotQuery}
DRAFT_TOOLS = {
    "create_facility_booking_request": (RequestAction.facility_booking, FacilityBookingTarget),
    "cancel_facility_booking": (RequestAction.facility_cancel, FacilityCancelTarget),
    "reschedule_facility_booking": (RequestAction.facility_reschedule, FacilityRescheduleTarget),
}


class FacilityToolCall(StrictModel):
    stepId: OpaqueId
    toolCallId: OpaqueId
    runMessageId: OpaqueId
    arguments: dict[str, Any]


@dataclass
class RunBudget:
    deadline: float
    calls: int = 0
    active_reads: int = 0
    steps: set[str] = field(default_factory=set)
    failures: dict[str, int] = field(default_factory=dict)
    recovery_required: bool = False


class FacilityTools:
    def __init__(self, service: ZRentService) -> None:
        self.service = service
        self._budgets: dict[str, RunBudget] = {}

    def _get_run(self, caller: CallerContext, message_id: str):
        with self.service.db.read() as conn:
            return conn.execute("""
                SELECT run_id, created_at FROM conversation_runs
                WHERE conversation_id = ? AND user_id = ? AND status = 'running'
                  AND 'msg_zrent_' || substr(run_id, 5) = ?
            """, (caller.conversation_id, caller.user_id, message_id)).fetchone()

    async def execute(self, caller: CallerContext, tool: FacilityToolName, call: FacilityToolCall) -> dict:
        if caller.actor_type != "agent":
            raise DomainError(403, "permission_denied", "A bound Agent runtime is required.")
        if not self.service.settings.zrent_enable_facilities:
            raise DomainError(422, "unsupported_action", "Facility tools are unavailable.")
        run = await asyncio.to_thread(self._get_run, caller, call.runMessageId)
        if not run:
            raise DomainError(409, "tool_budget_exceeded", "No active Run for this tool call.")
        run_id = run["run_id"]
        now = time.monotonic()
        for old_id, state in tuple(self._budgets.items()):
            if now >= state.deadline:
                del self._budgets[old_id]
        remaining = min(30, self.service.settings.zrent_run_timeout_seconds) - (
            _utc_now() - _parse_iso(run["created_at"])
        ).total_seconds()
        budget = self._budgets.setdefault(run_id, RunBudget(now + max(0, remaining)))
        budget.calls += 1
        budget.steps.add(call.stepId)
        if budget.calls > 6 or len(budget.steps) > 4 or now >= budget.deadline:
            raise DomainError(429, "tool_budget_exceeded", "Run tool budget reached.")

        schema = READ_TOOLS[tool] if tool in READ_TOOLS else DRAFT_TOOLS[tool][1]
        try:
            args = schema.model_validate(call.arguments)
        except ValidationError as exc:
            raise DomainError(
                422, "invalid_input", facility_validation_message(exc.errors(), prefix="arguments"),
            ) from None
        canonical = args.model_dump(mode="json")
        if tool == "find_facility_slots":
            canonical["facilityIds"].sort()
            canonical["preferences"] = canonical["preferences"] or {"courtMode": None}
        signature = _canonical_hash({"tool": tool, "arguments": canonical})
        if budget.failures.get(signature, 0) >= 2:
            raise DomainError(
                503, "tool_retry_exhausted", "Identical tool call reached its retry limit.",
                next_action=NextAction.refresh_request,
            )
        if budget.recovery_required:
            raise self._unknown()

        deadline = min(budget.deadline, now + (10 if tool == "find_facility_slots" else 5))
        try:
            if tool in READ_TOOLS:
                if budget.active_reads >= 2:
                    raise DomainError(429, "tool_budget_exceeded", "Concurrent facility read budget reached.")
                budget.active_reads += 1
                try:
                    async with asyncio.timeout(max(0, deadline - time.monotonic())):
                        await asyncio.to_thread(self.service.check_agent_badge, caller)
                        if tool == "list_facilities":
                            result = await asyncio.to_thread(self.service.list_facilities, args)
                        else:
                            result = await self.service.query_facility_slots(caller, args)
                            result = result.model_copy(update={
                                "items": result.items[:5],
                                "truncated": result.truncated or len(result.items) > 5,
                            })
                        return result.model_dump(mode="json")
                finally:
                    budget.active_reads -= 1
            return await self._draft(caller, run_id, call.stepId, DRAFT_TOOLS[tool][0], canonical, deadline)
        except TimeoutError:
            budget.failures[signature] = budget.failures.get(signature, 0) + 1
            raise DomainError(
                503, "tool_timeout", "Facility tool timed out.",
                retryable=True, next_action=NextAction.wait_service,
            ) from None
        except DomainError as exc:
            if exc.retryable:
                budget.failures[signature] = budget.failures.get(signature, 0) + 1
            if exc.code == "operation_outcome_unknown":
                budget.recovery_required = True
            raise

    def _claim_attempt(self, run_id: str, step: str, operation_id: str, intent_ref: str, deadline: float) -> bool:
        # The legacy offer_id column records the stable draft target reference for the Run.
        with self.service.db.write_transaction() as conn:
            if time.monotonic() >= deadline:
                return False
            if not conn.execute(
                "SELECT 1 FROM conversation_runs WHERE run_id = ? AND status = 'running'", (run_id,),
            ).fetchone():
                return False
            row = conn.execute("SELECT * FROM facility_runtime_drafts WHERE run_id = ?", (run_id,)).fetchone()
            if row and (row["offer_id"] != intent_ref or row["operation_id"] != operation_id):
                code = "tool_batch_conflict" if step == row["assistant_step_id"] else "idempotency_conflict"
                raise DomainError(409, code, "This Run already has a different draft intent.")
            if row:
                # Only the original execution may replay, and only after reconciliation.
                return False
            conn.execute("""
                INSERT INTO facility_runtime_drafts (run_id, operation_id, offer_id, assistant_step_id, attempts)
                VALUES (?, ?, ?, ?, 1)
            """, (run_id, operation_id, intent_ref, step))
            return True

    def _claim_replay(self, run_id: str, deadline: float) -> bool:
        with self.service.db.write_transaction() as conn:
            if time.monotonic() >= deadline:
                return False
            return conn.execute("""
                UPDATE facility_runtime_drafts SET attempts = 2
                WHERE run_id = ? AND attempts = 1
                  AND EXISTS (SELECT 1 FROM conversation_runs WHERE run_id = ? AND status = 'running')
            """, (run_id, run_id)).rowcount == 1

    def _reject(self, run_id: str) -> None:
        with self.service.db.write_transaction() as conn:
            conn.execute("UPDATE facility_runtime_drafts SET rejected = 1 WHERE run_id = ?", (run_id,))

    @staticmethod
    def _unknown() -> DomainError:
        return DomainError(
            503, "operation_outcome_unknown", "Check the original operation.",
            next_action=NextAction.check_operation,
        )

    async def _draft(
        self, caller: CallerContext, run_id: str, step: str, action: RequestAction, args: dict, deadline: float,
    ) -> dict:
        operation_id = _facility_draft_operation_id(run_id, action)
        intent_ref = args["slotOfferId"] if action == RequestAction.facility_booking else _canonical_hash(args)

        def create():
            return self.service.create_request(
                caller=caller, action=action, target=args, operation_id=operation_id,
            )[1]

        async def reconcile():
            result = await asyncio.to_thread(
                self.service.lookup_operation, caller=caller, operation_id=operation_id, action=action,
            )
            if result["found"] and result["status"] == "committed":
                return await asyncio.to_thread(self.service.get_request, caller=caller, request_id=result["requestId"])
            return None

        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                await asyncio.to_thread(self.service.check_agent_badge, caller)
                execute = await asyncio.to_thread(
                    self._claim_attempt, run_id, step, operation_id, intent_ref, deadline,
                )
                original = await reconcile() if not execute else None
                if original:
                    return original.model_dump(mode="json")
                if not execute:
                    raise DomainError(409, "tool_batch_conflict", "A draft is already being settled for this Run.")
                try:
                    async with asyncio.timeout(min(2, max(0, deadline - time.monotonic()))):
                        made = await asyncio.to_thread(create)
                        return made.model_dump(mode="json")
                except DomainError as exc:
                    if exc.status_code < 500:
                        await asyncio.to_thread(self._reject, run_id)
                    raise
                except (TimeoutError, sqlite3.OperationalError, ValueError, AttributeError, ConnectionError):
                    original = await reconcile()
                if original is None and await asyncio.to_thread(self._claim_replay, run_id, deadline):
                    try:
                        made = await asyncio.to_thread(create)
                        return made.model_dump(mode="json")
                    except (sqlite3.OperationalError, ValueError, AttributeError, ConnectionError):
                        original = await reconcile()
                if original is not None:
                    return original.model_dump(mode="json")
        except (TimeoutError, sqlite3.OperationalError, ConnectionError):
            pass
        raise self._unknown()
