"""Renter wallet delivery and operator invitations. Capabilities stay out of request URLs."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field, StringConstraints

from app.api.deps import resolve_caller, resolve_property_caller
from app.business.contracts import StrictModel
from app.business.service import CallerContext, DomainError


Kind = Literal["income", "residence"]
Wallet = Annotated[str, StringConstraints(min_length=50, max_length=50, pattern=r"^[1-9A-HJ-NP-Za-km-z]+$")]
Token = Annotated[str, StringConstraints(min_length=20, max_length=192, pattern=r"^[A-Za-z0-9_-]+$")]
ClaimId = Annotated[str, Path(pattern=r"^wc_[0-9a-f]{32}$")]
router = APIRouter(prefix="/api")


class Invite(StrictModel):
    kind: Kind
    renterId: str = Field(min_length=1, max_length=128)
    walletAccount: Wallet


class Prepare(StrictModel):
    kind: Kind
    walletAccount: Wallet
    invitationToken: Token | None = None


class Authorize(StrictModel):
    challenge: str = Field(min_length=1, max_length=1500)
    accountPublicKey: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    signature: dict[str, dict[str, str]] = Field(max_length=1)
    invitationToken: Token | None = None


class Session(StrictModel):
    claimSession: Token


class Issue(Session):
    holderDid: str = Field(pattern=r"^did:ccd:testnet:pkc:[0-9a-fA-F]{64}$")
    attemptId: str | None = Field(default=None, pattern=r"^wc_[0-9a-f]{32}$")


class Retry(Session):
    attemptId: str = Field(pattern=r"^wc_[0-9a-f]{32}$")


def renter(caller: CallerContext = Depends(resolve_caller)):
    if caller.actor_type != "renter":
        raise DomainError(403, "permission_denied", "Wallet delivery requires the renter's browser.")
    return caller.user_id


def claims(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.wallet_claims


@router.post("/property/credential-invitations", status_code=201, dependencies=[Depends(resolve_property_caller)])
def invite(body: Invite, service=Depends(claims)):
    return service.invite(body.renterId, body.walletAccount, body.kind)


@router.post("/credential-claims/prepare")
def prepare(body: Prepare, uid=Depends(renter), service=Depends(claims)):
    return service.prepare(uid, body.kind, body.walletAccount, body.invitationToken)


@router.post("/credential-claims/{claim_id}/account-key")
def account_key(claim_id: ClaimId, uid=Depends(renter), service=Depends(claims)):
    return service.account_key(uid, claim_id)


@router.post("/credential-claims/{claim_id}/authorize")
def authorize(claim_id: ClaimId, body: Authorize, uid=Depends(renter), service=Depends(claims)):
    return service.authorize(uid, claim_id, body.challenge, body.accountPublicKey, body.signature, body.invitationToken)


@router.post("/credential-claims/{claim_id}/issue")
def issue(claim_id: ClaimId, body: Issue, uid=Depends(renter), service=Depends(claims)):
    code, result = service.issue(uid, claim_id, body.claimSession, body.holderDid, body.attemptId)
    return JSONResponse(result, status_code=code, headers={"Cache-Control": "no-store"})


@router.post("/credential-claims/{claim_id}/retry")
def retry(claim_id: ClaimId, body: Retry, uid=Depends(renter), service=Depends(claims)):
    return service.retry(uid, claim_id, body.claimSession, body.attemptId)


@router.post("/credential-claims/{claim_id}/saved")
def saved(claim_id: ClaimId, body: Session, uid=Depends(renter), service=Depends(claims)):
    return service.status(uid, claim_id, body.claimSession, saved=True)


@router.post("/credential-claims/{claim_id}/status")
def status(claim_id: ClaimId, body: Session, uid=Depends(renter), service=Depends(claims)):
    return service.status(uid, claim_id, body.claimSession)
