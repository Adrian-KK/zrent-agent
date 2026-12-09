"""Sole room & parking zone catalog loader reading demo/rooms.json."""
import base64
import json
from pathlib import Path
from typing import Any

from app.business.contracts import RoomLayout, ZoneId


LAYOUT_ZH_TO_ENUM: dict[str, RoomLayout] = {
    "开间": RoomLayout.studio,
    "一居室": RoomLayout.one_br,
    "两居室": RoomLayout.two_br,
    "三居室": RoomLayout.three_br,
    "大平层": RoomLayout.flat,
    "顶层复式": RoomLayout.penthouse,
    "独栋别墅": RoomLayout.villa,
}

RULE_VERSION = "zrent-harbor-2026-11-28"


class RoomCatalog:
    def __init__(self, rooms_path: str | Path) -> None:
        raw = json.loads(Path(rooms_path).read_text(encoding="utf-8"))
        self.community: dict[str, Any] = raw["community"]
        self.currency: str = raw.get("currency", "USD")
        self.parking_zones: dict[str, dict[str, Any]] = {
            z["id"]: z for z in raw.get("parkingZones", [])
        }
        self.rooms_list: list[dict[str, Any]] = []
        self.rooms_by_id: dict[str, dict[str, Any]] = {}

        for item in raw["rooms"]:
            layout_zh = item["layout"]
            layout_code = LAYOUT_ZH_TO_ENUM[layout_zh].value
            zone = self.parking_zones.get(item["zoneId"], {})
            normalized = {
                "roomId": item["id"],
                "buildingId": item["buildingId"],
                "unitNumber": item.get("unitNumber"),
                "name": item["name"],
                "layout": layout_code,
                "layoutLabel": layout_zh,
                "zoneId": item["zoneId"],
                "parkingZoneName": zone.get("name", f"{item['zoneId']}区"),
                "areaSqM": item["areaSqM"],
                "floor": item.get("floor"),
                "levels": item.get("levels"),
                "orientation": item["orientation"],
                "monthlyRent": item["monthlyRent"],
                "minimumMonthlyIncome": item["minimumMonthlyIncome"],
                "currency": self.currency,
                "ruleVersion": RULE_VERSION,
            }
            self.rooms_list.append(normalized)
            self.rooms_by_id[normalized["roomId"]] = normalized

        buildings_by_zone: dict[str, set[str]] = {zone: set() for zone in self.parking_zones}
        zones_by_building: dict[str, set[str]] = {}
        for room in self.rooms_list:
            buildings_by_zone[room["zoneId"]].add(room["buildingId"])
            zones_by_building.setdefault(room["buildingId"], set()).add(room["zoneId"])

        self.buildings_by_zone = {
            zone: tuple(sorted(buildings)) for zone, buildings in buildings_by_zone.items()
        }
        self.community_buildings = tuple(sorted(zones_by_building))
        self.zones_by_building = {
            building: frozenset(zones) for building, zones in zones_by_building.items()
        }

    def get_room(self, room_id: str) -> dict[str, Any] | None:
        return self.rooms_by_id.get(room_id)

    def resolve_room_reference(self, reference: str) -> dict[str, Any] | None:
        """Resolve an explicit catalog ID or a fully qualified building/unit reference."""
        reference = reference.upper()
        exact = self.get_room(reference)
        if exact is not None:
            return exact
        matches = [
            room for room in self.rooms_list
            if room["unitNumber"] and reference == f'{room["buildingId"]}-{room["unitNumber"]}'
        ]
        return matches[0] if len(matches) == 1 else None

    def search_rooms(
        self,
        *,
        zone_id: ZoneId | None = None,
        layout: RoomLayout | None = None,
        floor_min: int | None = None,
        floor_max: int | None = None,
        rent_min: int | None = None,
        rent_max: int | None = None,
        cursor: str | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        matched: list[dict[str, Any]] = []
        for room in self.rooms_list:
            if zone_id is not None and room["zoneId"] != zone_id.value:
                continue
            if layout is not None and room["layout"] != layout.value:
                continue
            # Decision 1A: floor filter only matches units with an explicit `floor` (skips villas).
            if floor_min is not None or floor_max is not None:
                floor = room.get("floor")
                if floor is None:
                    continue
                if floor_min is not None and floor < floor_min:
                    continue
                if floor_max is not None and floor > floor_max:
                    continue
            if rent_min is not None and room["monthlyRent"] < rent_min:
                continue
            if rent_max is not None and room["monthlyRent"] > rent_max:
                continue
            matched.append(room)

        offset = 0
        if cursor:
            try:
                offset = int(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii"))
                if offset < 0:
                    raise ValueError("negative offset")
            except Exception as exc:
                raise ValueError("invalid cursor") from exc

        page = matched[offset : offset + limit]
        next_offset = offset + len(page)
        next_cursor = (
            base64.urlsafe_b64encode(str(next_offset).encode("ascii")).decode("ascii")
            if next_offset < len(matched)
            else None
        )
        return {
            "ok": True,
            "items": page,
            "totalMatched": len(matched),
            "nextCursor": next_cursor,
            "cardRef": {"kind": "room_list", "id": f"search:{offset}:{limit}"},
        }
