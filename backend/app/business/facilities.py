"""Read the current public facility rules for a New York business date."""
import json
from collections import defaultdict
from datetime import date, datetime

from app.business.facility_contracts import (
    FacilityBlackout,
    FacilityCatalogItem,
    FacilityCatalogResponse,
    FacilityKind,
    FacilityResource,
)
from app.business.facility_time import business_day_bounds, new_york_text, utc_text
from app.db.database import Database


def read_facility_catalog(db: Database, day: date, kind: FacilityKind | None) -> FacilityCatalogResponse:
    start, end = business_day_bounds(day)
    start_utc, end_utc = utc_text(start), utc_text(end) if end is not None else None
    items = []
    with db.read() as conn:
        conn.execute("BEGIN")  # Read rules, resources and blackouts from one SQLite snapshot.
        facilities = conn.execute("""
            SELECT f.facility_id, f.label, f.timezone, f.enabled, f.current_rule_version,
                   r.opening_windows_json, r.allowed_durations_json
            FROM facilities f
            JOIN facility_rule_versions r
                ON r.facility_id = f.facility_id AND r.rule_version = f.current_rule_version
            WHERE ? IS NULL OR EXISTS (
                SELECT 1 FROM facility_resources res WHERE res.facility_id = f.facility_id AND res.kind = ?
            )
            ORDER BY f.facility_id
            """, (kind, kind))
        for facility in facilities:
            facility_id = facility["facility_id"]
            enabled = bool(facility["enabled"])
            members = defaultdict(list)
            for member in conn.execute("""
                SELECT composite_id, member_id FROM facility_resource_members
                WHERE facility_id = ? ORDER BY member_id
                """, (facility_id,)):
                members[member["composite_id"]].append(member["member_id"])

            resources = [
                FacilityResource(
                    resourceId=resource["resource_id"], kind=resource["kind"], capacity=resource["capacity"],
                    memberResourceIds=members[resource["resource_id"]], enabled=enabled and bool(resource["enabled"]),
                )
                for resource in conn.execute("""
                    SELECT resource_id, kind, capacity, enabled
                    FROM facility_resources WHERE facility_id = ? ORDER BY resource_id
                    """, (facility_id,))
            ]
            blackouts = [
                FacilityBlackout(
                    resourceId=row["resource_id"],
                    startAt=new_york_text(datetime.fromisoformat(row["start_utc"].replace("Z", "+00:00"))),
                    endAt=new_york_text(datetime.fromisoformat(row["end_utc"].replace("Z", "+00:00"))),
                )
                for row in conn.execute("""
                    SELECT resource_id, start_utc, end_utc FROM facility_blackouts
                    WHERE facility_id = ? AND status = 'active' AND end_utc > ?
                        AND (? IS NULL OR start_utc < ?)
                    ORDER BY start_utc, end_utc, resource_id
                    """, (facility_id, start_utc, end_utc, end_utc))
            ]
            items.append(FacilityCatalogItem(
                facilityId=facility_id, label=facility["label"], timezone=facility["timezone"],
                ruleVersion=facility["current_rule_version"],
                openingWindows=json.loads(facility["opening_windows_json"]),
                durationMinutes=json.loads(facility["allowed_durations_json"]),
                resources=resources, enabled=enabled, blackouts=blackouts,
            ))
    return FacilityCatalogResponse(date=day, items=items)
