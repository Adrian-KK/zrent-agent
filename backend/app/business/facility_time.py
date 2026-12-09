"""New York business dates and UTC-hour scheduling rules for facilities."""
import re
from collections.abc import Iterator, Sequence
from datetime import date, datetime, time, timedelta, timezone
from importlib.resources import files
from zoneinfo import ZoneInfo


TIMEZONE_NAME = "America/New_York"
with files("tzdata").joinpath("zoneinfo", "America", "New_York").open("rb") as zone_file:
    NEW_YORK = ZoneInfo.from_file(zone_file, key=TIMEZONE_NAME)

HOUR = timedelta(hours=1)
FACILITY_TIMESTAMP_FORMAT = (
    "Use an RFC3339 timestamp in UTC (Z or +00:00), or the America/New_York local time "
    "with its matching numeric offset (-05:00 in winter or -04:00 in summer)."
)
FACILITY_DATETIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _as_utc(instant: datetime) -> datetime:
    if instant.utcoffset() is None:
        raise ValueError("A UTC offset is required")
    return instant.astimezone(timezone.utc)


def parse_facility_time(value: object) -> datetime:
    """Parse UTC or New York RFC3339 input into an unambiguous UTC instant."""
    if not isinstance(value, str) or not FACILITY_DATETIME.fullmatch(value):
        raise ValueError(FACILITY_TIMESTAMP_FORMAT)
    try:
        supplied = datetime.fromisoformat(value)
        instant = _as_utc(supplied)
        local = instant.astimezone(NEW_YORK)
        if value.endswith(("Z", "+00:00")) or supplied.utcoffset() == local.utcoffset():
            return instant
    except (ValueError, OverflowError) as exc:
        raise ValueError(FACILITY_TIMESTAMP_FORMAT) from exc
    raise ValueError(FACILITY_TIMESTAMP_FORMAT)


def utc_text(instant: datetime) -> str:
    return _as_utc(instant).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_york_text(instant: datetime) -> str:
    return _as_utc(instant).astimezone(NEW_YORK).isoformat(timespec="milliseconds")


def business_day_bounds(day: date) -> tuple[datetime, datetime | None]:
    """Return the UTC bounds of a New York business date."""
    start = _as_utc(datetime.combine(day, time.min, NEW_YORK))
    next_day = None if day == date.max else _as_utc(datetime.combine(day + timedelta(days=1), time.min, NEW_YORK))
    return start, next_day


def iter_open_intervals(
    time_min: datetime,
    time_max: datetime,
    duration_minutes: int,
    *,
    now: datetime,
    opening_windows: Sequence[tuple[int, int]],
    blackouts: Sequence[tuple[datetime, datetime]] = (),
) -> Iterator[tuple[datetime, datetime]]:
    """Yield possible UTC spans for one resource, before checking its allocations or calendar."""
    lower, upper, now = map(_as_utc, (time_min, time_max, now))
    if upper <= lower or type(duration_minutes) is not int or duration_minutes not in (60, 120):
        raise ValueError("Expected a positive time range and a 60 or 120 minute duration")
    # Normalize before comparisons to distinguish repeated local times during fall-back.
    blackouts_utc = [(_as_utc(start), _as_utc(end)) for start, end in blackouts]
    first = max(lower, now)
    start = first.replace(minute=0, second=0, microsecond=0)
    if start < lower or start <= now:
        if upper - start < HOUR:
            return
        start += HOUR

    duration = timedelta(minutes=duration_minutes)
    while upper - start >= duration:
        end = start + duration
        for index in range(duration_minutes // 60):
            slot = start + index * HOUR
            local = slot.astimezone(NEW_YORK)
            if (
                local.minute or local.second
                or not any(opens <= local.hour < closes for opens, closes in opening_windows)
                or any(slot < blocked_end and blocked_start < slot + HOUR
                       for blocked_start, blocked_end in blackouts_utc)
            ):
                break
        else:
            yield start, end
        start += HOUR
