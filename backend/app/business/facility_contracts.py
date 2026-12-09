"""Strict facility catalog, scheduling and property management contracts."""
import re
from datetime import date as Date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import AfterValidator, BeforeValidator, Field, StringConstraints, ValidationInfo, field_validator, model_validator

from app.business.contracts import CalendarSyncStatus, CourtMode, FacilityId, FacilityReference, StrictModel
from app.business.facility_time import FACILITY_TIMESTAMP_FORMAT, parse_facility_time


FacilityKind = Literal["exclusive", "capacity", "composite"]
Version = Annotated[int, Field(strict=True, ge=1)]
StartHour = Annotated[str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-3]):00$")]
EndHour = Annotated[str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-4]):00$")]
FacilityLocalTimestamp = Annotated[
    datetime,
    BeforeValidator(parse_facility_time),
    Field(description=FACILITY_TIMESTAMP_FORMAT, examples=["2026-12-09T12:00:00Z", "2026-12-09T07:00:00-05:00"]),
]
FacilityCatalogId = Annotated[FacilityId, Field(description="Facility ID from the catalog.", examples=["gym"])]
FacilityResourceId = Annotated[
    FacilityReference, Field(description="Bookable resource ID from the facility catalog.", examples=["gym-pool-1"])
]
FACILITY_CONTRACT_VERSION = "2026-12-03.facilities.v1"


def facility_validation_message(errors: list[dict], *, prefix: str | None = None) -> str:
    """Report declared field paths without echoing inputs or unknown field names."""
    details = []
    for error in errors:
        location = list(error["loc"])
        error_type = error["type"]
        if error_type == "extra_forbidden":
            location = location[:-1]
            reason = "contains an unsupported field"
        elif error_type == "missing":
            reason = "is required"
        elif error_type == "json_invalid":
            location = []
            reason = "must contain valid JSON"
        else:
            # Include only messages authored by our facility model validators.
            validation_error = error.get("ctx", {}).get("error")
            if isinstance(validation_error, ValueError):
                reason = str(validation_error)
            elif location and location[-1] in ("timeMin", "timeMax", "startAt", "endAt"):
                reason = FACILITY_TIMESTAMP_FORMAT
            else:
                reason = "has an invalid value"
        if prefix is not None:
            location.insert(0, prefix)
        field = ".".join(map(str, location)) or "body"
        details.append(f"{field}: {reason}")
    return "; ".join(dict.fromkeys(details))


class FacilityCatalogQuery(StrictModel):
    type: FacilityKind | None = None
    date: str | None = None

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str | None) -> str | None:
        if value is not None:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                raise ValueError("Expected YYYY-MM-DD")
            try:
                Date.fromisoformat(value)
            except ValueError:
                raise ValueError("Expected a valid YYYY-MM-DD date") from None
        return value


class FacilityOpeningWindow(StrictModel):
    startLocal: StartHour
    endLocal: EndHour

    @model_validator(mode="after")
    def validate_interval(self) -> "FacilityOpeningWindow":
        if self.endLocal <= self.startLocal:
            raise ValueError("Opening window must be positive")
        return self


def _validate_windows(windows: list[FacilityOpeningWindow]) -> list[FacilityOpeningWindow]:
    windows = sorted(windows, key=lambda window: window.startLocal)
    for previous, following in zip(windows, windows[1:]):
        if previous.endLocal > following.startLocal:
            raise ValueError("Opening windows must not overlap")
    return windows


def _unique(values: list) -> list:
    if len(set(values)) != len(values):
        raise ValueError("Values must be unique")
    return values


class FacilityResource(StrictModel):
    resourceId: FacilityResourceId
    kind: FacilityKind
    capacity: Annotated[int, Field(strict=True, ge=0)]
    memberResourceIds: Annotated[list[str], AfterValidator(_unique)]
    enabled: Annotated[bool, Field(strict=True)]


class FacilityBlackout(StrictModel):
    resourceId: FacilityResourceId | None
    startAt: str
    endAt: str


class FacilityRuleVersionExpectation(StrictModel):
    expectedRuleVersion: Version


class FacilityBlackoutCreate(FacilityRuleVersionExpectation):
    resourceId: FacilityResourceId | None = None
    startAt: FacilityLocalTimestamp
    endAt: FacilityLocalTimestamp

    @field_validator("startAt", "endAt", mode="before")
    @classmethod
    def reject_fractional_hours(cls, value: object) -> object:
        # datetime.fromisoformat truncates fractions shorter than one microsecond.
        if isinstance(value, str):
            local_time = value[:-1] if value.endswith("Z") else value[:-6]
            if local_time.partition(".")[2].strip("0"):
                raise ValueError("Blackout boundaries must be on the hour")
        return value

    @field_validator("startAt", "endAt")
    @classmethod
    def validate_hours(cls, value: datetime, info: ValidationInfo) -> datetime:
        if value.minute or value.second or value.microsecond:
            raise ValueError("Blackout boundaries must be on the hour")
        if info.field_name == "endAt" and "startAt" in info.data and value <= info.data["startAt"]:
            raise ValueError("endAt must be later than startAt")
        return value


class FacilityBlackoutLift(FacilityRuleVersionExpectation):
    expectedVersion: Version


class FacilityResourceRuleUpdate(FacilityRuleVersionExpectation):
    resourceId: FacilityResourceId
    capacity: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)] | None = None
    enabled: Annotated[bool, Field(strict=True)] | None = None

    @model_validator(mode="after")
    def validate_changes(self) -> "FacilityResourceRuleUpdate":
        changes = self.model_fields_set & {"capacity", "enabled"}
        if not changes or any(getattr(self, field) is None for field in changes):
            raise ValueError("Specify a non-null capacity, enabled, or both")
        return self


class FacilityRuleChange(StrictModel):
    ok: Literal[True] = True
    contractVersion: Literal["2026-12-03.facilities.v1"] = FACILITY_CONTRACT_VERSION
    facilityId: FacilityCatalogId
    ruleVersion: Version


class FacilityBlackoutChange(FacilityRuleChange, FacilityBlackout):
    blackoutId: FacilityReference
    version: Version
    status: Literal["active", "lifted"]


class FacilityResourceRuleChange(FacilityRuleChange):
    resourceId: FacilityResourceId
    capacity: Annotated[int, Field(strict=True, ge=0)]
    enabled: bool


class FacilityCatalogItem(StrictModel):
    facilityId: FacilityCatalogId
    label: str
    timezone: Literal["America/New_York"]
    ruleVersion: Version
    openingWindows: Annotated[list[FacilityOpeningWindow], AfterValidator(_validate_windows)]
    durationMinutes: Annotated[list[Literal[60, 120]], AfterValidator(_unique)]
    resources: list[FacilityResource]
    enabled: Annotated[bool, Field(strict=True)]
    blackouts: list[FacilityBlackout]


class FacilityCatalogResponse(StrictModel):
    ok: Literal[True] = True
    contractVersion: Literal["2026-12-03.facilities.v1"] = FACILITY_CONTRACT_VERSION
    date: Date
    items: list[FacilityCatalogItem]


class FacilitySlotPreferences(StrictModel):
    courtMode: CourtMode | None = None

    @model_validator(mode="after")
    def reject_explicit_null(self) -> "FacilitySlotPreferences":
        if "courtMode" in self.model_fields_set and self.courtMode is None:
            raise ValueError("courtMode must be half or full")
        return self


class FacilitySlotQuery(StrictModel):
    facilityIds: Annotated[list[FacilityCatalogId], Field(min_length=1, max_length=16, examples=[["gym"]]),
                           AfterValidator(_unique)]
    timeMin: FacilityLocalTimestamp
    timeMax: FacilityLocalTimestamp
    durationMinutes: Annotated[int, Field(strict=True)]
    preferences: FacilitySlotPreferences | None = None

    @field_validator("timeMax")
    @classmethod
    def validate_range(cls, value: datetime, info: ValidationInfo) -> datetime:
        if "timeMin" in info.data and not timedelta(0) < value - info.data["timeMin"] <= timedelta(days=7):
            raise ValueError("timeMax must be later than timeMin and no more than seven days after it")
        return value

    @field_validator("durationMinutes")
    @classmethod
    def validate_duration(cls, value: int) -> int:
        if value not in (60, 120):
            raise ValueError("Expected a 60 or 120 minute duration")
        return value

    @field_validator("preferences")
    @classmethod
    def validate_preferences(
        cls, value: FacilitySlotPreferences | None, info: ValidationInfo,
    ) -> FacilitySlotPreferences | None:
        if value is None or FacilityId.basketball not in info.data.get("facilityIds", []):
            raise ValueError("preferences requires basketball and must be an object")
        return value


class FacilitySlot(StrictModel):
    facilityId: FacilityCatalogId
    resourceId: FacilityResourceId
    resourceIds: Annotated[list[str], Field(min_length=1, max_length=16), AfterValidator(_unique)]
    startAt: str
    endAt: str
    timezone: Literal["America/New_York"]
    quantity: Literal[1]
    ruleVersion: Version


BookingStatus = Literal["confirmed", "cancelled", "superseded", "completed"]
BookingAction = Literal["prepare_cancel", "prepare_reschedule", "start_entry"]


class BookingDetailResponse(StrictModel):
    ok: Literal[True] = True
    contractVersion: Literal["2026-12-03.facilities.v1"] = FACILITY_CONTRACT_VERSION
    bookingId: str
    bookingVersion: Version
    status: BookingStatus
    calendarSyncStatus: CalendarSyncStatus
    slot: FacilitySlot
    requestId: str | None = None
    allowedActions: list[BookingAction] | None = None
    replacementBookingId: str | None = None


class FacilitySlotOffer(FacilitySlot):
    slotOfferId: str
    remaining: Annotated[int, Field(strict=True, ge=1)]
    checkedAt: str
    expiresAt: str


class FacilityResourceStatus(StrictModel):
    resourceId: FacilityResourceId
    status: Literal["ok", "unknown"]


class FacilitySlotQueryResponse(StrictModel):
    ok: Literal[True] = True
    contractVersion: Literal["2026-12-03.facilities.v1"] = FACILITY_CONTRACT_VERSION
    queryId: str
    queryStatus: Literal["complete", "partial"]
    warningCode: Literal["availability_unknown"] | None
    resourceStatuses: list[FacilityResourceStatus]
    truncated: bool
    items: list[FacilitySlotOffer]
