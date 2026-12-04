"""Issuer-only endpoints for Residence commitment proofs and replacement tracking."""

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.api.routes import issuer_tracker
from app.business.contracts import (
    CommitmentProofBody,
    CommitmentProofResponse,
    ReplacementStatusResponse,
    ReplacementTransactionBody,
    ReplacementTransactionResponse,
    WalletProof,
)
from app.business.service import DomainError
from app.issuer.replace_residence import ReplacementService, signer_unavailable
from app.issuer.track_residence import ResidenceIssuanceTracker


class _CommitmentRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                # Pydantic error details can embed the original proof request or arbitrary extra keys.
                raise DomainError(422, "invalid_input", "Invalid commitment replacement request.") from None

        return handle


router = APIRouter(
    prefix="/api/internal/issuer/credential-issues/{issue_id}/replacement", route_class=_CommitmentRoute,
)


def replacement_service(request: Request, tracker: ResidenceIssuanceTracker = Depends(issuer_tracker)) -> ReplacementService:
    signer = getattr(request.app.state, "commitment_signer", None)
    if signer is None:
        raise signer_unavailable()
    return ReplacementService(tracker.db, tracker.catalog, tracker.settings, signer)


@router.post("/commitment-proof", response_model=CommitmentProofResponse)
def sign_replacement(
    issue_id: str, body: CommitmentProofBody, service: ReplacementService = Depends(replacement_service),
) -> CommitmentProofResponse:
    replacement_id, proof = service.create_replacement_and_sign(
        issue_id, body.operationId, body.holderDid, body.commitmentHex,
    )
    return CommitmentProofResponse(replacementId=replacement_id, proof=WalletProof(**proof))


@router.post("/transaction", status_code=202, response_model=ReplacementTransactionResponse)
def report_transaction(
    issue_id: str, body: ReplacementTransactionBody, service: ReplacementService = Depends(replacement_service),
) -> ReplacementTransactionResponse:
    status = service.report_replacement_transaction(
        issue_id, body.replacementId, body.operationId, body.transactionHash, body.credentialPublicKey,
    )
    return ReplacementTransactionResponse(
        credentialIssueId=issue_id, replacementId=body.replacementId, trackingStatus=status,
    )


@router.get("/{replacement_id}", response_model=ReplacementStatusResponse, response_model_exclude_none=True)
def get_replacement(
    issue_id: str, replacement_id: str, service: ReplacementService = Depends(replacement_service),
) -> ReplacementStatusResponse:
    return ReplacementStatusResponse(**service.get_replacement(issue_id, replacement_id))
