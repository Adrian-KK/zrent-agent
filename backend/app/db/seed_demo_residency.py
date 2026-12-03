"""Explicitly prepare the B02 demo lease for the local occupancy walkthrough."""

import json
from datetime import datetime, timedelta, timezone

from app.business.catalog import RoomCatalog
from app.config import Settings
from app.db.database import Database


B02_DEMO_LEASE_ID = "lease-demo-b02"
B02_DEMO_OCCUPANCY_ID = "occ-demo-b02"
B02_DEMO_USER_ID = "renter-demo-b02"


def seed_b02_demo_lease(db: Database, property_id: str) -> None:
    now = datetime.now(timezone.utc)
    starts_at = (now - timedelta(days=1)).isoformat()
    ends_at = (now + timedelta(days=365)).isoformat()
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO leases (lease_id, property_id, user_id, room_id, holder_ref, status, starts_at, ends_at)
            VALUES (?, ?, ?, 'B02', 'holder-demo-b02', 'active', ?, ?)
            ON CONFLICT (lease_id) DO NOTHING
            """,
            (B02_DEMO_LEASE_ID, property_id, B02_DEMO_USER_ID, starts_at, ends_at),
        )
        conn.execute(
            """
            INSERT INTO occupancies (occupancy_id, lease_id)
            VALUES (?, ?)
            ON CONFLICT (occupancy_id) DO NOTHING
            """,
            (B02_DEMO_OCCUPANCY_ID, B02_DEMO_LEASE_ID),
        )


if __name__ == "__main__":
    settings = Settings()
    catalog = RoomCatalog(settings.zrent_rooms_path)
    if catalog.get_room("B02") is None:
        raise SystemExit("B02 is missing from the demo room catalog.")
    seed_b02_demo_lease(Database(settings.zrent_db_path), catalog.community["id"])
    print(json.dumps({"occupancyId": B02_DEMO_OCCUPANCY_ID, "userId": B02_DEMO_USER_ID}))
