"""Strict facility catalog, scheduling and property management contracts."""
import re
from datetime import date as Date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import AfterValidator, BeforeValidator, Field, StringConstraints, field_validator, model_validator

from app.business.contracts import CalendarSyncStatus, CourtMode, FacilityId, FacilityReference, StrictModel
from app.business.facility_time import parse_facility_time


FacilityKind = Literal["exclusive", "capacity", "composite"]
Version = Annotated[int, Field(strict=True, ge=1)]
StartHour = Annotated[str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-3]):00$")]
EndHour = Annotated[str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-4]):00$")]
FacilityLocalTimestamp = Annotated[datetime, BeforeValidator(parse_facility_time)]
FACILITY_CONTRACT_VERSION = "2026-12-03.facilities.v1"


class FacilityCatalogQuery(StrictModel):
    type: FacilityKind | None = None
    date: str | None = None

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str | None) -> str | None:
        if value is not None:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                raise ValueError("Expected YYYY-MM-DD")
            Date.fromisoformat(value)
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
    resourceId: str
    kind: FacilityKind
    capacity: Annotated[int, Field(strict=True, ge=0)]
    memberResourceIds: Annotated[list[str], AfterValidator(_unique)]
    enabled: Annotated[bool, Field(strict=True)]


class FacilityBlackout(StrictModel):
    resourceId: str | None
    startAt: str
    endAt: str


class FacilityRuleVersionExpectation(StrictModel):
    expectedRuleVersion: Version


class FacilityBlackoutCreate(FacilityRuleVersionExpectation):
    resourceId: FacilityReference | None = None
    startAt: FacilityLocalTimestamp
    endAt: FacilityLocalTimestamp

    @field_validator("startAt", "endAt", mode="before")
    @classmethod
    def reject_fractional_hours(cls, value: object) -> object:
        # datetime.fromisoformat truncates fractions shorter than one microsecond.
        if isinstance(value, str) and value[:-6].partition(".")[2].strip("0"):
            raise ValueError("Blackout boundaries must be on the hour")
        return value

    @model_validator(mode="after")
    def validate_hours(self) -> "FacilityBlackoutCreate":
        if self.endAt <= self.startAt or any(
            value.minute or value.second or value.microsecond for value in (self.startAt, self.endAt)
        ):
            raise ValueError("Blackout must have positive duration and whole-hour boundaries")
        return self


class FacilityBlackoutLift(FacilityRuleVersionExpectation):
    expectedVersion: Version


class FacilityResourceRuleUpdate(FacilityRuleVersionExpectation):
    resourceId: FacilityReference
    capacity: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)] | None = None
    enabled: Annotated[bool, Field(strict=True)] | None = None

    @model_validator(mode="after")
    def validate_changes(self) -> "FacilityResourceRuleUpdate":
        changes = self.model_fields_set & {"capacity", "enabled"}
        if not changes or any(getattr(self, field) is None for field in changes):
            raise ValueError("Specify capacity, enabled, or both")
        return self


class FacilityRuleChange(StrictModel):
    ok: Literal[True] = True
    contractVersion: Literal["2026-12-03.facilities.v1"] = FACILITY_CONTRACT_VERSION
    facilityId: FacilityId
    ruleVersion: Version


class FacilityBlackoutChange(FacilityRuleChange, FacilityBlackout):
    blackoutId: FacilityReference
    version: Version
    status: Literal["active", "lifted"]


class FacilityResourceRuleChange(FacilityRuleChange):
    resourceId: FacilityReference
    capacity: Annotated[int, Field(strict=True, ge=0)]
    enabled: bool


class FacilityCatalogItem(StrictModel):
    facilityId: FacilityId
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
    facilityIds: Annotated[list[FacilityId], Field(min_length=1, max_length=16), AfterValidator(_unique)]
    timeMin: FacilityLocalTimestamp
    timeMax: FacilityLocalTimestamp
    durationMinutes: Annotated[int, Field(strict=True)]
    preferences: FacilitySlotPreferences | None = None

    @model_validator(mode="after")
    def validate_query(self) -> "FacilitySlotQuery":
        if not timedelta(0) < self.timeMax - self.timeMin <= timedelta(days=7):
            raise ValueError("Expected a positive range of at most seven days")
        if self.durationMinutes not in (60, 120):
            raise ValueError("Expected a 60 or 120 minute duration")
        if "preferences" in self.model_fields_set and (
            self.preferences is None or FacilityId.basketball not in self.facilityIds
        ):
            raise ValueError("preferences requires basketball")
        return self


class FacilitySlot(StrictModel):
    facilityId: FacilityId
    resourceId: str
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
    resourceId: str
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
