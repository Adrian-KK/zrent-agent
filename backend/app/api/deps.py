"""Trusted caller authentication and ConversationBinding resolution."""
import uuid
from secrets import compare_digest
from fastapi import Depends, Header, Request

from app.business.contracts import NextAction
from app.business.service import CallerContext, DomainError, PropertyCaller, ZRentService


def get_service(request: Request) -> ZRentService:
    return request.app.state.zrent_service


def resolve_property_caller(
    request: Request,
    x_zrent_property_token: str | None = Header(default=None),
    x_trace_id: str | None = Header(default=None),
) -> PropertyCaller:
    svc = get_service(request)
    secret = svc.settings.zrent_property_service_token
    expected = secret.get_secret_value() if secret is not None else ""
    if not expected or not x_zrent_property_token or not compare_digest(
        x_zrent_property_token.encode(), expected.encode()
    ):
        raise DomainError(403, "permission_denied", "确认入住需要物业专用身份。")

    return PropertyCaller(
        property_id=svc.catalog.community["id"],
        trace_id=x_trace_id or f"trc_{uuid.uuid4().hex[:12]}",
    )


def resolve_caller(
    request: Request,
    x_zrent_user_id: str | None = Header(default=None),
    x_zrent_service_token: str | None = Header(default=None),
    x_zrent_runtime_session_id: str | None = Header(default=None),
    x_trace_id: str | None = Header(default=None),
) -> CallerContext:
    svc = get_service(request)
    trace_id = x_trace_id or f"trc_{uuid.uuid4().hex[:12]}"

    # Path A: Trusted OpenCode / Agent runtime using service token + ConversationBinding
    if x_zrent_service_token is not None:
        if x_zrent_service_token != svc.settings.zrent_service_token:
            raise DomainError(401, "unauthenticated", "无效的服务端认证凭据。")
        if not x_zrent_runtime_session_id:
            raise DomainError(401, "unauthenticated", "Agent 调用必须携带有效的运行时会话绑定。")
        binding = svc.resolve_runtime_session(x_zrent_runtime_session_id)
        if not binding:
            raise DomainError(401, "unauthenticated", "未找到有效的 ConversationBinding 会话绑定。")
        return CallerContext(
            actor_type="agent",
            user_id=binding["user_id"],
            principal=f"agent:{binding['agent_profile_id']}:user:{binding['user_id']}",
            agent_profile_id=binding["agent_profile_id"],
            conversation_id=binding["conversation_id"],
            runtime_session_id=binding["runtime_session_id"],
            trace_id=trace_id,
        )

    # Path B: Authenticated renter GUI/CLI session
    if x_zrent_user_id and x_zrent_user_id.strip():
        uid = x_zrent_user_id.strip()
        return CallerContext(
            actor_type="renter",
            user_id=uid,
            principal=f"renter:{uid}",
            agent_profile_id=svc.settings.zrent_default_agent_profile_id,
            trace_id=trace_id,
        )

    raise DomainError(
        401,
        "unauthenticated",
        "未登录或缺少可信身份凭据。",
        next_action=NextAction.none,
    )


def resolve_booking_reader(
    request: Request,
    x_zrent_property_token: str | None = Header(default=None),
    x_zrent_user_id: str | None = Header(default=None),
    x_zrent_service_token: str | None = Header(default=None),
    x_zrent_runtime_session_id: str | None = Header(default=None),
    x_trace_id: str | None = Header(default=None),
) -> CallerContext | PropertyCaller:
    if x_zrent_property_token is not None:
        try:
            return resolve_property_caller(request, x_zrent_property_token, x_trace_id)
        except DomainError:
            raise DomainError(401, "unauthenticated", "Invalid property credentials.") from None
    caller = resolve_caller(request, x_zrent_user_id, x_zrent_service_token, x_zrent_runtime_session_id, x_trace_id)
    if caller.actor_type != "renter":
        raise DomainError(401, "unauthenticated", "An authenticated renter or property reader is required.")
    return caller


def require_facility_catalog(
    caller: CallerContext = Depends(resolve_caller),
    svc: ZRentService = Depends(get_service),
) -> CallerContext:
    if not svc.settings.zrent_enable_facilities:
        raise DomainError(422, "unsupported_action", "社区设施功能当前未启用。")
    svc.check_agent_badge(caller)
    return caller
