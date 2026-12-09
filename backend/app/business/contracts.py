"""Canonical enums, strict Pydantic DTOs, and error envelopes for ZRent S1."""
from enum import Enum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator


class StrictModel(BaseModel):
    """Rejects unknown fields (including model-supplied userId/threshold/challenge/etc.)."""
    model_config = ConfigDict(extra="forbid")


class ZoneId(str, Enum):
    A = "A"
    B = "B"
    C = "C"
    D = "D"
    E = "E"


class RoomLayout(str, Enum):
    """Finalized Decision 1A: 7-way layout enum matching demo/rooms.json."""
    studio = "studio"
    one_br = "1br"
    two_br = "2br"
    three_br = "3br"
    flat = "flat"
    penthouse = "penthouse"
    villa = "villa"


class ReviewTag(str, Enum):
    """Finalized Decision 2B: 5 core English category keys."""
    property_service = "property_service"
    facility_maintenance = "facility_maintenance"
    living_environment = "living_environment"
    safety_parking = "safety_parking"
    other = "other"


class FacilityId(str, Enum):
    """Finalized Decision 4A: 6 fixed top-level facility IDs."""
    basketball = "basketball"
    soccer = "soccer"
    gym = "gym"
    pool = "pool"
    tennis = "tennis"
    board_game_room = "board_game_room"


class CourtMode(str, Enum):
    """Used in find_facility_slots preferences when querying basketball."""
    full = "full"
    half = "half"


class RequestAction(str, Enum):
    income_precheck = "income_precheck"
    parking_general = "parking_general"
    resident_review = "resident_review"
    facility_booking = "facility_booking"
    facility_cancel = "facility_cancel"
    facility_reschedule = "facility_reschedule"


class ProofStatus(str, Enum):
    not_required = "not_required"
    not_started = "not_started"
    awaiting_proof = "awaiting_proof"
    verifying = "verifying"
    verified = "verified"
    proof_not_obtained = "proof_not_obtained"
    user_cancelled = "user_cancelled"
    expired = "expired"
    verification_failed = "verification_failed"
    service_error = "service_error"


class BusinessStatus(str, Enum):
    draft = "draft"
    awaiting_confirmation = "awaiting_confirmation"
    awaiting_proof = "awaiting_proof"
    processing = "processing"
    completed = "completed"
    confirmed = "confirmed"
    published = "published"
    cancelled = "cancelled"
    slot_conflict = "slot_conflict"
    stale_version = "stale_version"
    expired = "expired"
    failed = "failed"


class CalendarSyncStatus(str, Enum):
    not_applicable = "not_applicable"
    pending = "pending"
    synced = "synced"
    retrying = "retrying"
    failed = "failed"


class WaitReason(str, Enum):
    none = "none"
    waiting_user = "waiting_user"
    waiting_wallet = "waiting_wallet"
    waiting_property = "waiting_property"
    waiting_service = "waiting_service"


class NextAction(str, Enum):
    """Finalized Decision 5A: 11 locked nextAction enum values."""
    open_confirm_card = "open_confirm_card"
    open_wallet = "open_wallet"
    wait_property = "wait_property"
    wait_service = "wait_service"
    choose_another_room = "choose_another_room"
    choose_another_slot = "choose_another_slot"
    refresh_request = "refresh_request"
    start_new_request = "start_new_request"
    check_operation = "check_operation"
    open_entry_qr = "open_entry_qr"
    none = "none"


class CardRef(BaseModel):
    kind: Literal["request", "room", "room_list", "residency"]
    id: str


class ErrorDetail(BaseModel):
    code: str
    retryable: bool
    nextAction: NextAction
    message: str


class ErrorEnvelope(BaseModel):
    ok: Literal[False] = False
    error: ErrorDetail


# Residence commitment-proof / replacement DTOs (issuer-only endpoints).
# Moved here from app/api/commitment_routes.py (design §5 follow-up #5) so the
# canonical DTOs live in one place. The endpoints stay in commitment_routes.py.
# Honesty note (design D2): there is no Schnorr opening proof yet, so the
# signing endpoint signs a caller-provided commitment point; operator auth
# covers WHO may request a signature, not whether the signed value is correct.
# The building value must come from the backend claim task, and the endpoint
# only accepts the fixed tag "buildingId" and the configured Residence
# registry — never arbitrary message bytes or a caller-chosen registry.
TrackingStatus = Literal["awaiting_registration", "pending", "issued", "rejected", "expired"]


class CommitmentProofBody(StrictModel):
    operationId: str
    holderDid: str
    commitmentHex: str


class WalletProof(StrictModel):
    proofPurpose: Literal["assertionMethod"]
    proofValue: str
    type: Literal["Ed25519Signature2020"]
    verificationMethod: str


class CommitmentProofResponse(StrictModel):
    replacementId: str
    proof: WalletProof


class OriginalCommitmentProofResponse(StrictModel):
    credentialIssueId: str
    proof: WalletProof


class ReplacementTransactionBody(StrictModel):
    replacementId: str
    operationId: str
    transactionHash: str
    credentialPublicKey: str


class ReplacementTransactionResponse(StrictModel):
    credentialIssueId: str
    replacementId: str
    trackingStatus: TrackingStatus


class ReplacementStatusResponse(StrictModel):
    replacementId: str
    trackingStatus: TrackingStatus
    transactionHash: str | None = None
    validUntil: str | None = None
    credentialStatus: str | None = None


class IncomeTarget(StrictModel):
    roomId: str = Field(..., min_length=1, max_length=32)


class ParkingTarget(StrictModel):
    zoneId: ZoneId | None = None

    @model_validator(mode="after")
    def reject_null_zone(self) -> "ParkingTarget":
        if "zoneId" in self.model_fields_set and self.zoneId is None:
            raise ValueError("zoneId must be omitted or set to a valid parking zone")
        return self


ReviewDraftId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ReviewVersion = Annotated[int, Field(strict=True, ge=1)]


class ResidentReviewTarget(StrictModel):
    draftId: ReviewDraftId
    draftVersion: ReviewVersion


FACILITY_ACTIONS = frozenset({
    RequestAction.facility_booking, RequestAction.facility_cancel, RequestAction.facility_reschedule,
})
FacilityReference = Annotated[str, Field(strict=True, min_length=1, max_length=128, pattern=r"\S")]


class FacilityBookingTarget(StrictModel):
    slotOfferId: FacilityReference


class FacilityCancelTarget(StrictModel):
    bookingId: FacilityReference
    expectedVersion: Annotated[int, Field(strict=True, ge=1)]


class FacilityRescheduleTarget(FacilityCancelTarget):
    slotOfferId: FacilityReference


class CreateRequestBody(StrictModel):
    action: RequestAction | Literal["parking_exclusive"]
    target: dict[str, Any]


class ReviewDraftContent(StrictModel):
    body: str = Field(min_length=1)
    tags: list[ReviewTag]

    @field_validator("body")
    @classmethod
    def reject_blank_body(cls, body: str) -> str:
        if not body.strip():
            raise ValueError("review body must contain text")
        return body

    @field_validator("tags")
    @classmethod
    def deduplicate_tags(cls, tags: list[ReviewTag]) -> list[ReviewTag]:
        return list(dict.fromkeys(tags))


class ReviewDraftUpdateBody(ReviewDraftContent):
    expectedVersion: ReviewVersion


class ReviewDraftCreateBody(ReviewDraftContent):
    communityId: Annotated[str, StringConstraints(min_length=1)]
    draftId: ReviewDraftId | None = None
    expectedVersion: ReviewVersion | None = None

    @model_validator(mode="after")
    def validate_update_pair(self) -> "ReviewDraftCreateBody":
        if self.model_fields_set.intersection({"draftId", "expectedVersion"}) and (
            self.draftId is None or self.expectedVersion is None
        ):
            raise ValueError("draftId and expectedVersion must be supplied together")
        return self


class ReviewDraftResult(StrictModel):
    ok: Literal[True] = True
    draftId: str
    draftVersion: int
    requestId: str
    bodyPreview: str


class PublicReview(StrictModel):
    body: str
    tags: list[ReviewTag]
    verifiedAt: str
    validUntil: str
    historical: bool


class PublicReviewList(StrictModel):
    ok: Literal[True] = True
    items: list[PublicReview]
    nextCursor: str | None


class ConfirmOccupancyBody(StrictModel):
    expectedVersion: int = Field(..., ge=1)


class OccupancyLookup(BaseModel):
    occupancyId: str
    leaseId: str
    version: int
    confirmedAt: str | None


class OccupancyConfirmation(BaseModel):
    ok: Literal[True] = True
    occupancyId: str
    version: int
    confirmedAt: str
    credentialIssueId: str
    occupancyStatus: Literal["confirmed"] = "confirmed"
    credentialStatus: Literal["pending_issuance"] = "pending_issuance"


class OccupancyRevocation(StrictModel):
    ok: Literal[True] = True
    occupancyId: str
    version: int
    revokedAt: str
    chainRevocationStatus: Literal["not_requested"] = "not_requested"


class ResidenceAssociationBody(ConfirmOccupancyBody):
    bookingId: str = Field(min_length=1, max_length=128)


class ResidenceAssociation(StrictModel):
    ok: Literal[True] = True
    occupancyId: str
    version: int
    holderAssociationStatus: Literal["verified"] = "verified"


class TrackResidenceIssuanceBody(StrictModel):
    transactionHash: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    holderRef: str = Field(min_length=1, max_length=256)
    credentialPublicKey: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    operationId: str | None = Field(default=None, min_length=8, max_length=128)


class ClaimResidenceIssuanceBody(StrictModel):
    holderRef: str = Field(min_length=1, max_length=256)
    operationId: str = Field(min_length=8, max_length=128)


class ResidenceIssuanceJob(BaseModel):
    credentialIssueId: str
    holderRef: str
    buildingId: str
    registryIndex: int
    registrySubindex: int


class ResidenceIssuanceClaim(BaseModel):
    ok: Literal[True] = True
    job: ResidenceIssuanceJob | None


class ResidenceIssuanceTracking(BaseModel):
    ok: Literal[True] = True
    credentialIssueId: str
    trackingStatus: Literal["pending", "issued", "rejected"]


class ResidencyStatus(BaseModel):
    ok: Literal[True] = True
    occupancyStatus: Literal["not_confirmed", "confirmed"] = "not_confirmed"
    credentialStatus: Literal["not_started", "pending_issuance", "issued", "revoked"] = "not_started"
    issuanceStage: Literal[
        "awaiting_issuer", "issuer_claimed", "awaiting_finality", "registration_rejected", "record_unverified"
    ] | None = None
    issuerTrackingEnabled: bool | None = None
    registrationExplorerUrl: str | None = None
    roomId: str | None = None
    roomName: str | None = None
    buildingId: str | None = None
    zoneId: str | None = None


class EmptyRenterActionBody(StrictModel):
    pass


class HistoryClearResult(BaseModel):
    cleared: Literal[True] = True
    deleted: dict[str, int]


class ConsentBody(StrictModel):
    expectedVersion: int = Field(..., ge=1)
    confirmedContentVersion: int | None = Field(default=None, ge=1)


class PresentationSubmitBody(StrictModel):
    outcome: Literal["presentation", "proof_not_obtained", "user_cancelled"] = "presentation"
    presentation: dict[str, Any] | None = None

    @model_validator(mode="after")
    def check_payload(self) -> "PresentationSubmitBody":
        if self.outcome == "presentation" and not self.presentation:
            raise ValueError("presentation is required when outcome is 'presentation'")
        if self.outcome != "presentation" and self.presentation is not None:
            raise ValueError("presentation must be omitted for non-presentation wallet outcomes")
        return self


class CreateConversationBody(StrictModel):
    runtimeSessionId: str | None = Field(default=None, min_length=1, max_length=128)


class CreateRunBody(StrictModel):
    locale: Literal["en", "zh"] = "en"
    clientMessageId: str = Field(..., min_length=1, max_length=128)
    text: str = Field(..., min_length=1, max_length=4000)
    stream: bool = True
    sceneHint: str | None = Field(default=None, max_length=64)


class RequestEnvelope(BaseModel):
    ok: Literal[True] = True
    contractVersion: str
    requestId: str
    version: int
    action: RequestAction
    proofStatus: ProofStatus
    businessStatus: BusinessStatus
    calendarSyncStatus: CalendarSyncStatus
    waitReason: WaitReason
    nextAction: NextAction
    cardRef: CardRef
    verificationUrl: str
    data: dict[str, Any]
