"""S1 REST API routes under /api."""
import asyncio
import json
from secrets import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import SecurityScopes

from app.api.deps import (
    get_service, require_facility_catalog, resolve_booking_reader, resolve_caller, resolve_property_caller,
)
from app.business.contracts import (
    FACILITY_ACTIONS,
    EmptyRenterActionBody,
    ErrorEnvelope,
    FacilityReference,
    HistoryClearResult,
    ClaimResidenceIssuanceBody,
    ConfirmOccupancyBody,
    ConsentBody,
    CreateConversationBody,
    CreateRequestBody,
    CreateRunBody,
    NextAction,
    OccupancyConfirmation,
    OccupancyLookup,
    OccupancyRevocation,
    PresentationSubmitBody,
    PublicReviewList,
    RequestAction,
    RequestEnvelope,
    ResidenceAssociation,
    ResidenceAssociationBody,
    ResidenceIssuanceClaim,
    ResidenceIssuanceTracking,
    ResidencyStatus,
    ReviewDraftCreateBody,
    ReviewDraftResult,
    ReviewDraftUpdateBody,
    TrackResidenceIssuanceBody,
    RoomLayout,
    ZoneId,
)
from app.business.facility_contracts import (
    FacilityCatalogId,
    BookingDetailResponse, FacilityBlackoutChange, FacilityBlackoutCreate, FacilityBlackoutLift,
    FacilityCatalogQuery, FacilityCatalogResponse, FacilityResourceRuleChange, FacilityResourceRuleUpdate,
    FacilitySlotQuery, FacilitySlotQueryResponse,
)
from app.business.service import CallerContext, DomainError, PropertyCaller, ZRentService
from app.issuer.track_residence import ResidenceIssuanceTracker
from app.payments.contracts import CreatePaymentBody, Payment, PaymentList, ReportTransactionBody, ResourceId
from app.payments.service import PaymentService
from app.runtime.conversation import ConversationRuntime, reply_language
from app.runtime.facility_tools import FacilityToolCall, FacilityToolName


router = APIRouter(prefix="/api")


def get_conversation_runtime(request: Request) -> ConversationRuntime | None:
    return request.app.state.conversation_runtime


def get_payment_service(request: Request) -> PaymentService:
    return request.app.state.payments


async def _run_events(run: dict, task: asyncio.Task[dict] | None):
    def event(name: str, seq: int, data: dict) -> str:
        body = json.dumps({"runId": run["runId"], "seq": seq, **data}, ensure_ascii=False)
        return f"event: {name}\ndata: {body}\n\n"

    seq = 1
    if task is not None:
        yield event("run.started", seq, {"statusUrl": run["statusUrl"]})
        seq += 1
        while not task.done():
            done, _ = await asyncio.wait((task,), timeout=10)
            if not done:
                yield ": waiting\n\n"
        run = task.result()
    result = run.get("result") or {}
    if result.get("text"):
        yield event("message.delta", seq, {"text": result["text"]})
        seq += 1
    for card in result.get("cards", []):
        yield event("card.updated", seq, card)
        seq += 1
    terminal = {"failed": "run.failed", "cancelled": "run.cancelled"}.get(run["status"], "run.completed")
    yield event(terminal, seq, run)


@router.get("/me/residency")
def get_residency_status(
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> ResidencyStatus:
    return svc.get_residency_status(caller=caller)


@router.get("/me/payment-progress")
def get_payment_progress(
    response: Response,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
    payments: PaymentService = Depends(get_payment_service),
) -> dict[str, bool]:
    response.headers["Cache-Control"] = "private, no-store"
    return {"paymentsEnabled": payments.enabled, "paymentConfirmed": svc.current_rent_paid(caller)}


@router.post("/me/residency/issue")
def self_issue_residency(
    body: EmptyRenterActionBody,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> ResidencyStatus:
    return svc.self_issue_residency(caller=caller)


@router.post("/me/history/clear")
def clear_own_history(
    body: EmptyRenterActionBody,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> HistoryClearResult:
    return svc.clear_own_history(caller=caller)


@router.get("/property/occupancies")
def lookup_occupancy_by_lease(
    lease_id: Annotated[str, Query(min_length=1)],
    caller: PropertyCaller = Depends(resolve_property_caller),
    svc: ZRentService = Depends(get_service),
) -> OccupancyLookup:
    return svc.lookup_occupancy_by_lease(caller=caller, lease_id=lease_id)


@router.post("/property/occupancies/{occupancy_id}/confirm")
def confirm_occupancy(
    occupancy_id: str,
    body: ConfirmOccupancyBody,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: PropertyCaller = Depends(resolve_property_caller),
    svc: ZRentService = Depends(get_service),
) -> OccupancyConfirmation:
    if not idempotency_key or not idempotency_key.strip():
        raise DomainError(422, "invalid_input", "确认入住必须提供 Idempotency-Key 请求头。")
    return svc.confirm_occupancy(
        caller=caller,
        occupancy_id=occupancy_id,
        expected_version=body.expectedVersion,
        operation_id=idempotency_key.strip(),
    )


@router.post("/property/occupancies/{occupancy_id}/revoke")
def revoke_occupancy(
    occupancy_id: str,
    body: ConfirmOccupancyBody,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: PropertyCaller = Depends(resolve_property_caller),
    svc: ZRentService = Depends(get_service),
) -> OccupancyRevocation:
    key = idempotency_key.strip() if idempotency_key else ""
    if not key or len(key) > 128:
        raise DomainError(422, "invalid_input", "Invalid Idempotency-Key.")
    return svc.revoke_occupancy(
        caller=caller, occupancy_id=occupancy_id, expected_version=body.expectedVersion, operation_id=key,
    )


@router.post("/property/occupancies/{occupancy_id}/verify-residence-holder")
def verify_residence_holder(
    occupancy_id: str,
    body: ResidenceAssociationBody,
    caller: PropertyCaller = Depends(resolve_property_caller),
    svc: ZRentService = Depends(get_service),
) -> ResidenceAssociation:
    return svc.verify_residence_holder(
        caller=caller, occupancy_id=occupancy_id, expected_version=body.expectedVersion, booking_id=body.bookingId,
    )


ORIGINAL_COMMITMENT_SCOPE = "original_commitment"


def issuer_tracker(
    request: Request,
    security_scopes: SecurityScopes,
    x_zrent_issuer_token: str | None = Header(default=None),
) -> ResidenceIssuanceTracker:
    tracker: ResidenceIssuanceTracker = request.app.state.residence_issuance
    secret = tracker.settings.zrent_issuer_service_token
    # Original commitment signing checks its own availability after issuer authentication.
    require_enabled_tracker = ORIGINAL_COMMITMENT_SCOPE not in security_scopes.scopes
    if (require_enabled_tracker and not tracker.enabled) or secret is None or not x_zrent_issuer_token or not compare_digest(
        x_zrent_issuer_token.encode(), secret.get_secret_value().encode()
    ):
        raise DomainError(403, "permission_denied", "需要签发服务专用身份。")
    return tracker


@router.post("/internal/issuer/credential-issues/claim")
def claim_residence_issuance(
    body: ClaimResidenceIssuanceBody,
    tracker: ResidenceIssuanceTracker = Depends(issuer_tracker),
) -> ResidenceIssuanceClaim:
    return tracker.claim(body)


@router.post("/internal/issuer/credential-issues/{issue_id}/transaction", status_code=202)
def track_residence_issuance(
    issue_id: str,
    body: TrackResidenceIssuanceBody,
    tracker: ResidenceIssuanceTracker = Depends(issuer_tracker),
) -> ResidenceIssuanceTracking:
    return tracker.submit(issue_id, body)


@router.get("/rooms")
def search_rooms(
    zoneId: ZoneId | None = Query(default=None),
    layout: RoomLayout | None = Query(default=None),
    floorMin: int | None = Query(default=None, ge=1),
    floorMax: int | None = Query(default=None, ge=1),
    rentMin: int | None = Query(default=None, ge=0),
    rentMax: int | None = Query(default=None, ge=0),
    cursor: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=5, ge=1, le=50),
    svc: ZRentService = Depends(get_service),
) -> dict:
    if floorMin is not None and floorMax is not None and floorMin > floorMax:
        raise DomainError(422, "invalid_input", "floorMin 不能大于 floorMax。")
    if rentMin is not None and rentMax is not None and rentMin > rentMax:
        raise DomainError(422, "invalid_input", "rentMin 不能大于 rentMax。")
    try:
        return svc.catalog.search_rooms(
            zone_id=zoneId,
            layout=layout,
            floor_min=floorMin,
            floor_max=floorMax,
            rent_min=rentMin,
            rent_max=rentMax,
            cursor=cursor,
            limit=limit,
        )
    except ValueError as exc:
        raise DomainError(422, "invalid_input", str(exc)) from exc


@router.get("/rooms/{room_id}")
def get_room(
    room_id: str,
    svc: ZRentService = Depends(get_service),
) -> dict:
    room = svc.catalog.get_room(room_id)
    if not room:
        raise DomainError(404, "not_found_or_not_owned", f"房源 {room_id} 不存在。")
    return {
        "ok": True,
        "room": room,
        "cardRef": {"kind": "room", "id": room["roomId"]},
    }


async def validate_facility_catalog_request(
    request: Request,
    _: CallerContext = Depends(require_facility_catalog),
) -> None:
    for field in ("type", "date"):
        if len(request.query_params.getlist(field)) > 1:
            raise DomainError(422, "invalid_input", f"query.{field}: supply this field only once")
    async for chunk in request.stream():
        if chunk:
            raise DomainError(422, "invalid_input", "body: the facility catalog accepts query parameters only")


FACILITY_VALIDATION_RESPONSE = {422: {"model": ErrorEnvelope, "description": "Invalid facility field"}}


@router.get("/facilities", dependencies=[Depends(validate_facility_catalog_request)],
            responses=FACILITY_VALIDATION_RESPONSE)
def list_facilities(
    query: Annotated[FacilityCatalogQuery, Query()],
    svc: ZRentService = Depends(get_service),
) -> FacilityCatalogResponse:
    return svc.list_facilities(query)


@router.post("/facility-slot-queries", responses=FACILITY_VALIDATION_RESPONSE)
async def query_facility_slots(
    body: FacilitySlotQuery,
    request: Request,
    response: Response,
    caller: CallerContext = Depends(require_facility_catalog),
    svc: ZRentService = Depends(get_service),
) -> FacilitySlotQueryResponse:
    if request.query_params:
        raise DomainError(422, "invalid_input", "query: facility slot queries accept a JSON body only")
    response.headers["Cache-Control"] = "no-store"
    return await svc.query_facility_slots(caller, body)


def validate_facility_property_request(request: Request) -> None:
    if request.query_params:
        raise DomainError(422, "invalid_input", "query: facility rule operations accept a JSON body only")


FacilityOperationKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]


@router.post("/property/facilities/{facility_id}/blackouts", dependencies=[Depends(validate_facility_property_request)],
             responses=FACILITY_VALIDATION_RESPONSE)
def create_facility_blackout(
    facility_id: FacilityCatalogId,
    body: FacilityBlackoutCreate,
    operation_id: FacilityOperationKey,
    caller: PropertyCaller = Depends(resolve_property_caller),
    svc: ZRentService = Depends(get_service),
) -> FacilityBlackoutChange:
    return svc.change_facility_rule(caller, facility_id.value, operation_id, body)


@router.post(
    "/property/facilities/{facility_id}/blackouts/{blackout_id}/lift",
    dependencies=[Depends(validate_facility_property_request)],
    responses=FACILITY_VALIDATION_RESPONSE,
)
def lift_facility_blackout(
    facility_id: FacilityCatalogId,
    blackout_id: FacilityReference,
    body: FacilityBlackoutLift,
    operation_id: FacilityOperationKey,
    caller: PropertyCaller = Depends(resolve_property_caller),
    svc: ZRentService = Depends(get_service),
) -> FacilityBlackoutChange:
    return svc.change_facility_rule(caller, facility_id.value, operation_id, body, blackout_id=blackout_id)


@router.post("/property/facilities/{facility_id}/rules", dependencies=[Depends(validate_facility_property_request)],
             responses=FACILITY_VALIDATION_RESPONSE)
def update_facility_resource_rule(
    facility_id: FacilityCatalogId,
    body: FacilityResourceRuleUpdate,
    operation_id: FacilityOperationKey,
    caller: PropertyCaller = Depends(resolve_property_caller),
    svc: ZRentService = Depends(get_service),
) -> FacilityResourceRuleChange:
    return svc.change_facility_rule(caller, facility_id.value, operation_id, body)


@router.get("/conversations")
def list_conversations(
    response: Response,
    before: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=15, ge=1, le=50),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    if caller.actor_type != "renter":
        raise DomainError(403, "permission_denied", "只允许租客查看自己的对话历史。")
    response.headers["Cache-Control"] = "no-store"
    return svc.list_conversations(caller=caller, before=before, limit=limit)


@router.delete("/conversations")
@router.delete("/conversations/{conversation_id}")
def archive_chats(conversation_id: str | None = None, caller: CallerContext = Depends(resolve_caller),
                  svc: ZRentService = Depends(get_service)) -> dict:
    return svc.archive_chats(caller, conversation_id)


@router.get("/conversations/{conversation_id}/runs")
def list_conversation_runs(
    conversation_id: str,
    response: Response,
    before: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=25, ge=1, le=50),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    if caller.actor_type != "renter":
        raise DomainError(403, "permission_denied", "只允许租客查看自己的对话历史。")
    response.headers["Cache-Control"] = "no-store"
    return svc.list_conversation_runs(caller=caller, conversation_id=conversation_id, before=before, limit=limit)


@router.post("/conversations", status_code=201)
async def create_conversation(
    body: CreateConversationBody,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
    runtime: ConversationRuntime | None = Depends(get_conversation_runtime),
) -> dict:
    if caller.actor_type != "renter":
        raise DomainError(403, "permission_denied", "会话需由已认证租客创建。")
    if runtime is not None:
        if body.runtimeSessionId is not None:
            raise DomainError(422, "invalid_input", "运行时会话由服务端创建。")
        return await runtime.create_conversation(caller)
    return svc.create_conversation(
        user_id=caller.user_id,
        runtime_session_id=body.runtimeSessionId,
    )


RUN_RESULT_CONTENT = {
    "application/json": {"schema": {"type": "object"}},
    "text/event-stream": {"schema": {"type": "string"}},
}


@router.post(
    "/conversations/{conversation_id}/runs",
    status_code=201,
    responses={
        200: {"description": "Completed run replay", "content": RUN_RESULT_CONTENT},
        201: {"description": "Run created", "content": RUN_RESULT_CONTENT},
        202: {"description": "Run is already in progress",
              "content": {"application/json": RUN_RESULT_CONTENT["application/json"]}},
        422: {"model": ErrorEnvelope, "description": "Invalid request field"},
    },
)
async def create_run(
    conversation_id: str,
    body: CreateRunBody,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
    runtime: ConversationRuntime | None = Depends(get_conversation_runtime),
) -> Response:
    if caller.actor_type != "renter":
        raise DomainError(403, "permission_denied", "只允许租客发起会话轮次。")
    status_code, payload = svc.create_run(
        caller=caller,
        conversation_id=conversation_id,
        client_message_id=body.clientMessageId,
        text=body.text,
        reply_locale=reply_language(body.text, body.locale),
    )
    if runtime is None:
        return JSONResponse(payload, status_code=status_code)
    task = runtime.start(caller, payload, body.text) if payload["status"] == "running" else None
    if status_code == 202:
        return JSONResponse(payload, status_code=202)
    if body.stream:
        return StreamingResponse(
            _run_events(payload, task),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    result = await asyncio.shield(task) if task is not None else payload
    return JSONResponse(result, status_code=status_code)


@router.get("/conversations/{conversation_id}/runs/{run_id}")
def get_run(
    conversation_id: str,
    run_id: str,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
    runtime: ConversationRuntime | None = Depends(get_conversation_runtime),
) -> dict:
    if runtime is not None:
        return runtime.read_run(caller, conversation_id, run_id)
    return svc.get_run(caller=caller, conversation_id=conversation_id, run_id=run_id)


@router.post("/conversations/{conversation_id}/runs/{run_id}/cancel")
async def cancel_run(
    conversation_id: str,
    run_id: str,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
    runtime: ConversationRuntime | None = Depends(get_conversation_runtime),
) -> dict:
    if caller.actor_type != "renter":
        raise DomainError(403, "permission_denied", "只允许租客取消会话轮次。")
    if runtime is not None:
        return await runtime.cancel(caller, conversation_id, run_id)
    return svc.cancel_run(caller=caller, conversation_id=conversation_id, run_id=run_id)


@router.post(
    "/requests", status_code=201,
    responses={
        200: {"model": RequestEnvelope, "description": "Existing request"},
        201: {"model": RequestEnvelope, "description": "Request created"},
        422: {"model": ErrorEnvelope, "description": "Invalid request field"},
    },
)
def create_request(
    body: CreateRequestBody,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    if not idempotency_key or not idempotency_key.strip():
        raise DomainError(
            422,
            "invalid_input",
            "创建申请必须提供 Idempotency-Key 请求头。",
            next_action=NextAction.none,
        )
    status_code, envelope = svc.create_request(
        caller=caller,
        action=body.action,
        target=body.target,
        operation_id=idempotency_key.strip(),
    )
    response.status_code = status_code
    if envelope.action in FACILITY_ACTIONS:
        response.headers["Cache-Control"] = "no-store"
    return envelope.model_dump()


@router.post("/payments", status_code=201, responses={200: {"model": Payment}})
def create_payment(
    body: CreatePaymentBody,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    caller: CallerContext = Depends(resolve_caller),
    payments: PaymentService = Depends(get_payment_service),
) -> Payment:
    if not idempotency_key.strip():
        raise DomainError(422, "invalid_input", "创建付款意向需要 Idempotency-Key。")
    response.status_code, payment = payments.create(caller, body, idempotency_key.strip())
    return payment


@router.get("/payments")
def list_payments(
    lease_id: Annotated[ResourceId, Query(alias="leaseId")],
    caller: CallerContext = Depends(resolve_caller),
    payments: PaymentService = Depends(get_payment_service),
) -> PaymentList:
    return payments.list_for_lease(caller, lease_id)


@router.get("/payments/{payment_id}")
def get_payment(
    payment_id: str,
    caller: CallerContext = Depends(resolve_caller),
    payments: PaymentService = Depends(get_payment_service),
) -> Payment:
    return payments.get(caller, payment_id)


@router.post("/payments/{payment_id}/transaction", status_code=202)
def report_payment_transaction(
    payment_id: str,
    body: ReportTransactionBody,
    response: Response,
    caller: CallerContext = Depends(resolve_caller),
    payments: PaymentService = Depends(get_payment_service),
) -> Payment:
    payment = payments.report(caller, payment_id, body)
    if payment.status != "pending":
        response.status_code = 200
    return payment


@router.post("/payments/{payment_id}/cancel")
def cancel_payment(
    payment_id: str,
    caller: CallerContext = Depends(resolve_caller),
    payments: PaymentService = Depends(get_payment_service),
) -> Payment:
    return payments.cancel(caller, payment_id)


@router.post("/review-drafts", status_code=201, responses={200: {"description": "Existing or updated review draft"}})
def create_review_draft(
    body: ReviewDraftCreateBody,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> ReviewDraftResult:
    status_code, draft = svc.create_review_draft(
        caller=caller, body=body, operation_id=idempotency_key.strip() if idempotency_key else None,
    )
    response.status_code = status_code
    return draft


@router.patch("/review-drafts/{draft_id}")
def update_review_draft(
    draft_id: str,
    body: ReviewDraftUpdateBody,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> ReviewDraftResult:
    return svc.update_review_draft(
        caller=caller, draft_id=draft_id, body=body,
        operation_id=idempotency_key.strip() if idempotency_key else None,
    )


@router.get("/communities/{community_id}/reviews")
def list_public_reviews(
    community_id: str,
    cursor: int | None = Query(default=None, ge=1, le=2**63 - 1),
    limit: int = Query(default=5, ge=1, le=50),
    svc: ZRentService = Depends(get_service),
) -> PublicReviewList:
    return svc.list_public_reviews(community_id=community_id, cursor=cursor, limit=limit)


@router.get("/requests")
def list_my_requests(
    response: Response,
    type: Annotated[list[RequestAction] | None, Query()] = None,
    from_ts: str | None = Query(default=None, alias="from"),
    to_ts: str | None = Query(default=None, alias="to"),
    cursor: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=5, ge=1, le=50),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    result = svc.list_my_requests(
        caller=caller,
        types=type,
        from_ts=from_ts,
        to_ts=to_ts,
        cursor=cursor,
        limit=limit,
    )
    if any(item["action"] in FACILITY_ACTIONS for item in result["items"]):
        response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/requests/{request_id}")
def get_request_status(
    request_id: str,
    response: Response,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    envelope = svc.get_request(caller=caller, request_id=request_id)
    if envelope.action in FACILITY_ACTIONS:
        response.headers["Cache-Control"] = "no-store"
    return envelope.model_dump()


@router.get("/bookings")
def booking_schedule(response: Response, offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100),
                     caller: CallerContext = Depends(resolve_caller), svc: ZRentService = Depends(get_service)) -> dict:
    if caller.actor_type != "renter":
        raise DomainError(403, "permission_denied", "Renter access required.")
    response.headers["Cache-Control"] = "no-store"
    return svc.booking_schedule(caller, offset=offset, limit=limit)


@router.delete("/booking-request-history")
@router.delete("/booking-request-history/{request_id}")
def hide_finished_facility_requests(request_id: str | None = None, caller: CallerContext = Depends(resolve_caller),
                                    svc: ZRentService = Depends(get_service)) -> dict:
    return svc.hide_finished_facility_requests(caller, request_id)


@router.delete("/booking-history")
@router.delete("/booking-history/{booking_id}")
def hide_booking_history(booking_id: str | None = None, caller: CallerContext = Depends(resolve_caller),
                         svc: ZRentService = Depends(get_service)) -> dict:
    return svc.hide_booking_history(caller, booking_id)


@router.get("/bookings/{booking_id}", response_model_exclude_none=True)
def get_booking_detail(
    booking_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"\S")],
    response: Response,
    caller: CallerContext | PropertyCaller = Depends(resolve_booking_reader),
    svc: ZRentService = Depends(get_service),
) -> BookingDetailResponse:
    response.headers["Cache-Control"] = "no-store"
    return svc.get_facility_booking(caller=caller, booking_id=booking_id)


@router.post("/requests/{request_id}/consent")
def record_consent(
    request_id: str,
    body: ConsentBody,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    if not idempotency_key or not idempotency_key.strip():
        raise DomainError(422, "invalid_input", "确认授权必须提供 Idempotency-Key 请求头。")
    status_code, envelope = svc.record_consent(
        caller=caller,
        request_id=request_id,
        expected_version=body.expectedVersion,
        confirmed_content_version=body.confirmedContentVersion,
        operation_id=idempotency_key.strip(),
    )
    if status_code == 409:
        raise DomainError(
            409, "stale_version", "Refresh the original booking before confirming.",
            next_action=NextAction.refresh_request, headers={"Cache-Control": "no-store"},
        )
    response.status_code = status_code
    if envelope.action in FACILITY_ACTIONS:
        response.headers["Cache-Control"] = "no-store"
    return envelope.model_dump()


@router.get("/requests/{request_id}/proof-request")
def get_proof_request(
    request_id: str,
    response: Response,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return svc.get_proof_request(caller=caller, request_id=request_id)


@router.post("/requests/{request_id}/presentation")
def submit_presentation(
    request_id: str,
    body: PresentationSubmitBody,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    status_code, envelope = svc.submit_presentation(
        caller=caller,
        request_id=request_id,
        outcome=body.outcome,
        presentation=body.presentation,
        operation_id=idempotency_key,
    )
    response.status_code = status_code
    if envelope.action in FACILITY_ACTIONS:
        response.headers["Cache-Control"] = "no-store"
    return envelope.model_dump()


@router.get("/internal/agent/operations/{operation_id}")
def lookup_operation(
    operation_id: str,
    response: Response,
    action: RequestAction = Query(...),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    if action in FACILITY_ACTIONS:
        response.headers["Cache-Control"] = "no-store"
    return svc.lookup_operation(
        caller=caller,
        operation_id=operation_id,
        action=action,
    )


@router.post("/internal/agent/facility-tools/{tool}", include_in_schema=False)
async def invoke_facility_tool(
    tool: FacilityToolName,
    body: FacilityToolCall,
    request: Request,
    response: Response,
    caller: CallerContext = Depends(resolve_caller),
) -> dict:
    if request.query_params:
        raise DomainError(422, "invalid_input", "Facility tools only accept a JSON body.")
    response.headers["Cache-Control"] = "no-store"
    return await request.app.state.facility_tools.execute(caller, tool, body)
