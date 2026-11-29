"""S1 REST API routes under /api."""
from secrets import compare_digest
from typing import Annotated
from fastapi import APIRouter, Depends, Header, Query, Request, Response

from app.api.deps import get_service, resolve_caller, resolve_property_caller
from app.business.contracts import (
    ClaimResidenceIssuanceBody,
    ConfirmOccupancyBody,
    ConsentBody,
    CreateConversationBody,
    CreateRequestBody,
    CreateRunBody,
    NextAction,
    OccupancyConfirmation,
    PresentationSubmitBody,
    RequestAction,
    ResidenceIssuanceClaim,
    ResidenceIssuanceTracking,
    ResidencyStatus,
    TrackResidenceIssuanceBody,
    RoomLayout,
    ZoneId,
)
from app.business.service import CallerContext, DomainError, PropertyCaller, ZRentService
from app.issuer.track_residence import ResidenceIssuanceTracker


router = APIRouter(prefix="/api")


@router.get("/me/residency")
def get_residency_status(
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> ResidencyStatus:
    return svc.get_residency_status(caller=caller)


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


def issuer_tracker(
    request: Request,
    x_zrent_issuer_token: str | None = Header(default=None),
) -> ResidenceIssuanceTracker:
    tracker: ResidenceIssuanceTracker = request.app.state.residence_issuance
    secret = tracker.settings.zrent_issuer_service_token
    if not tracker.enabled or secret is None or not x_zrent_issuer_token or not compare_digest(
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


@router.post("/conversations", status_code=201)
def create_conversation(
    body: CreateConversationBody,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    if caller.actor_type != "renter":
        raise DomainError(403, "permission_denied", "会话需由已认证租客创建。")
    return svc.create_conversation(
        user_id=caller.user_id,
        runtime_session_id=body.runtimeSessionId,
    )


@router.post("/conversations/{conversation_id}/runs")
def create_run(
    conversation_id: str,
    body: CreateRunBody,
    response: Response,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    status_code, payload = svc.create_run(
        caller=caller,
        conversation_id=conversation_id,
        client_message_id=body.clientMessageId,
        text=body.text,
    )
    response.status_code = status_code
    return payload


@router.get("/conversations/{conversation_id}/runs/{run_id}")
def get_run(
    conversation_id: str,
    run_id: str,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    return svc.get_run(caller=caller, conversation_id=conversation_id, run_id=run_id)


@router.post("/conversations/{conversation_id}/runs/{run_id}/cancel")
def cancel_run(
    conversation_id: str,
    run_id: str,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    return svc.cancel_run(caller=caller, conversation_id=conversation_id, run_id=run_id)


@router.post("/requests")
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
    return envelope.model_dump()


@router.get("/requests")
def list_my_requests(
    type: Annotated[list[RequestAction] | None, Query()] = None,
    from_ts: str | None = Query(default=None, alias="from"),
    to_ts: str | None = Query(default=None, alias="to"),
    cursor: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=5, ge=1, le=50),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    return svc.list_my_requests(
        caller=caller,
        types=type,
        from_ts=from_ts,
        to_ts=to_ts,
        cursor=cursor,
        limit=limit,
    )


@router.get("/requests/{request_id}")
def get_request_status(
    request_id: str,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    envelope = svc.get_request(caller=caller, request_id=request_id)
    return envelope.model_dump()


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
    response.status_code = status_code
    return envelope.model_dump()


@router.get("/requests/{request_id}/proof-request")
def get_proof_request(
    request_id: str,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    return svc.get_proof_request(caller=caller, request_id=request_id)


@router.post("/requests/{request_id}/presentation")
def submit_presentation(
    request_id: str,
    body: PresentationSubmitBody,
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    envelope = svc.submit_presentation(
        caller=caller,
        request_id=request_id,
        outcome=body.outcome,
        presentation=body.presentation,
    )
    return envelope.model_dump()


@router.get("/internal/agent/operations/{operation_id}")
def lookup_operation(
    operation_id: str,
    action: RequestAction = Query(...),
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> dict:
    return svc.lookup_operation(
        caller=caller,
        operation_id=operation_id,
        action=action,
    )
