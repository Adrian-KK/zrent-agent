"""Authenticated browser and terminal endpoints for facility access."""

import re
from hmac import compare_digest
from logging import LogRecord, getLogger
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Request
from fastapi.responses import JSONResponse

from app.business.facility_access import FacilityAccess
from app.business.facility_access_config import TerminalCaller
from app.business.facility_access_contracts import EmptyAccessBody, EntryBody, EntryOptionsBody, PasskeyRegisterBody
from app.business.service import CallerContext, DomainError


router = APIRouter(prefix="/api")
AccessId = Annotated[str, Path(min_length=1, max_length=128, pattern=r"\S")]
AccessKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"\S")]
_ENTRY_PATH = re.compile(r"/api/bookings/[^/]+/entry(?:-options)?/?$")


def _omit_access_protocol_paths(record: LogRecord) -> bool:
    # Uvicorn puts the full path and query in the third formatting argument.
    if isinstance(record.args, tuple) and len(record.args) == 5 and isinstance(record.args[2], str):
        path = record.args[2].partition("?")[0]
        return not ("/api/access/" in path or _ENTRY_PATH.search(path))
    return True


getLogger("uvicorn.access").addFilter(_omit_access_protocol_paths)


def _access(request: Request) -> FacilityAccess:
    access = request.app.state.facility_access
    if not access.enabled:
        raise DomainError(422, "unsupported_action", "Facility entry is disabled.")
    return access


def _renter(request: Request, access: FacilityAccess = Depends(_access)) -> CallerContext:
    headers = request.headers
    if any(header in headers for header in (
        "x-zrent-service-token", "x-zrent-property-token", "x-zrent-issuer-token", "x-zrent-terminal-token",
    )):
        raise DomainError(403, "permission_denied", "An authenticated renter is required.")
    user_ids = headers.getlist("x-zrent-user-id")
    gateway_tokens = headers.getlist("x-zrent-access-gateway-token")
    user_id = user_ids[0].strip() if len(user_ids) == 1 else ""
    if (
        not user_id or len(user_id) > 128 or len(gateway_tokens) != 1
        or not compare_digest(gateway_tokens[0].encode(), access.deployment.gateway_token)
    ):
        raise DomainError(401, "unauthenticated", "An authenticated renter session is required.")
    if request.url.scheme != "https" or headers.getlist("origin") != [access.deployment.origin]:
        raise DomainError(403, "permission_denied", "Invalid browser origin for facility entry.")
    request.state.access_actor = "renter"
    principal = f"renter:{user_id}"
    group = "submit" if request.scope["route"].name == "access_entry" else "query"
    access.limit(group, principal)
    return CallerContext("renter", user_id, principal, "")


def _terminal(request: Request, access: FacilityAccess = Depends(_access)) -> TerminalCaller:
    tokens = request.headers.getlist("x-zrent-terminal-token")
    caller = access.deployment.authenticate_terminal(tokens[0]) if len(tokens) == 1 else None
    if caller is None or request.url.scheme != "https":
        raise DomainError(401, "unauthenticated", "An authenticated HTTPS terminal is required.")
    request.state.access_actor = "terminal"
    access.limit("terminal", caller.principal)
    return caller


def _check_input(request: Request) -> None:
    if request.query_params or (
        request.method == "POST" and (
            len(request.headers.getlist("idempotency-key")) != 1
            or request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json"
        )
    ) or (
        request.method == "GET" and (
            request.headers.get("content-length", "0") != "0" or "transfer-encoding" in request.headers
        )
    ):
        raise DomainError(422, "invalid_input", "Invalid facility access request.")


Access = Annotated[FacilityAccess, Depends(_access)]
Renter = Annotated[CallerContext, Depends(_renter)]
Terminal = Annotated[TerminalCaller, Depends(_terminal)]


def _reply(status: int, data: dict) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})


@router.post("/access/passkeys/options", status_code=201, responses={200: {"description": "Existing result for the idempotency key"}})
def access_passkey_options(request: Request, caller: Renter, access: Access, key: AccessKey, body: EmptyAccessBody):
    _check_input(request)
    return _reply(*access.passkey_options(caller, key))


@router.post("/access/passkeys", status_code=201, responses={200: {"description": "Existing result for the idempotency key"}})
def access_passkey_register(request: Request, caller: Renter, access: Access, key: AccessKey, body: PasskeyRegisterBody):
    _check_input(request)
    return _reply(*access.register(caller, key, body))


@router.post("/access/terminal-challenges", status_code=201, responses={200: {"description": "Existing result for the idempotency key"}})
def access_terminal_challenge(request: Request, caller: Terminal, access: Access, key: AccessKey, body: EmptyAccessBody):
    _check_input(request)
    return _reply(*access.terminal_challenge(caller, key))


@router.post("/bookings/{booking_id}/entry-options", status_code=201, responses={200: {"description": "Existing result for the idempotency key"}})
def access_entry_options(request: Request, caller: Renter, access: Access, booking_id: AccessId,
                         key: AccessKey, body: EntryOptionsBody):
    _check_input(request)
    return _reply(*access.entry_options(caller, booking_id, key, body))


@router.post("/bookings/{booking_id}/entry")
def access_entry(request: Request, caller: Renter, access: Access, booking_id: AccessId, key: AccessKey, body: EntryBody):
    _check_input(request)
    return _reply(200, access.entry(caller, booking_id, key, body))


@router.get("/access/terminal-challenges/{challenge_id}/result")
def access_terminal_result(request: Request, caller: Terminal, access: Access, challenge_id: AccessId):
    _check_input(request)
    return _reply(200, access.terminal_result(caller, challenge_id))
