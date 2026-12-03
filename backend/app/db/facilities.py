"""Facility schema, incremental migration and catalog seeds."""
import json
import sqlite3


SOCCER_CALENDAR_ID = (
    "c22f48c5008c85be467b3e68ca218b73055b3ec0dfd49039ec0dc0df8b5c6e09@group.calendar.google.com"
)


def utc_timestamp_check(column: str) -> str:
    # The modifier forces SQLite to normalize dates and hour 24 before comparison.
    return (
        f"{column} IS strftime('%Y-%m-%dT%H:%M:%fZ', {column}, '+0 seconds')"
        f" AND substr({column}, 1, 4) <> '0000'"
    )


def _utc_hour(column: str) -> str:
    return f"{utc_timestamp_check(column)} AND substr({column}, 15) = '00:00.000Z'"


RESOURCE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS facility_resources (
    resource_id TEXT NOT NULL PRIMARY KEY CHECK (resource_id <> ''),
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    kind TEXT NOT NULL CHECK (kind IN ('exclusive', 'capacity', 'composite')),
    label TEXT NOT NULL,
    calendar_id TEXT,
    capacity INTEGER NOT NULL CHECK (typeof(capacity) = 'integer'),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    CHECK (
        (kind = 'exclusive' AND capacity = 1)
        OR (kind = 'capacity' AND capacity > 0)
        OR (kind = 'composite' AND capacity = 0 AND calendar_id IS NULL)
    ),
    CONSTRAINT facility_soccer_calendar_required CHECK (
        resource_id <> 'soccer-field-1' OR (calendar_id IS NOT NULL AND calendar_id <> '')
    ),
    CONSTRAINT facility_seed_calendar_pending CHECK (
        enabled = 0 OR kind = 'composite' OR calendar_id IS NOT NULL
        -- These fixed seeds still await their controlled calendar bindings.
        OR (facility_id = 'basketball' AND resource_id IN (
            'basketball-1-left', 'basketball-1-right', 'basketball-2-left', 'basketball-2-right'
        ))
        OR (facility_id = 'gym' AND resource_id = 'gym-pool-1')
        OR (facility_id = 'pool' AND resource_id = 'pool-lane-access-1')
        OR (facility_id = 'tennis' AND resource_id IN ('tennis-court-1', 'tennis-court-2'))
        OR (facility_id = 'board_game_room' AND resource_id = 'board-game-room-1')
    ),
    UNIQUE (facility_id, resource_id)
);
"""

MEMBER_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS facility_resource_members (
    facility_id TEXT NOT NULL,
    composite_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    PRIMARY KEY (composite_id, member_id),
    UNIQUE (member_id),
    CHECK (composite_id <> member_id),
    CHECK (
        facility_id = 'basketball' AND (
            (composite_id = 'basketball-full-1' AND member_id IN ('basketball-1-left', 'basketball-1-right'))
            OR (composite_id = 'basketball-full-2' AND member_id IN ('basketball-2-left', 'basketball-2-right'))
        )
    ),
    FOREIGN KEY (facility_id, composite_id) REFERENCES facility_resources(facility_id, resource_id),
    FOREIGN KEY (facility_id, member_id) REFERENCES facility_resources(facility_id, resource_id)
);
"""

RESOURCE_INDEX_SQL = (
    """
CREATE UNIQUE INDEX IF NOT EXISTS idx_facility_resources_calendar
    ON facility_resources(calendar_id) WHERE calendar_id IS NOT NULL;
    """,
    """
CREATE INDEX IF NOT EXISTS idx_facility_resources_enabled_kind
    ON facility_resources(facility_id, enabled, kind);
    """,
)

RESOURCE_KIND_TRIGGER_SQL = """
CREATE TRIGGER IF NOT EXISTS facility_resource_kind_in_use
BEFORE UPDATE OF kind ON facility_resources
WHEN (NEW.kind <> 'exclusive' AND EXISTS (
    SELECT 1 FROM facility_resource_members WHERE member_id = OLD.resource_id
))
OR (NEW.kind <> 'composite' AND EXISTS (
    SELECT 1 FROM facility_resource_members WHERE composite_id = OLD.resource_id
))
OR (NEW.kind = 'composite' AND EXISTS (
    SELECT 1 FROM facility_slots WHERE resource_id = OLD.resource_id
))
BEGIN
    SELECT RAISE(ABORT, 'facility resource kind is in use');
END;
"""


def member_check_sql(statement: str) -> str:
    return f"""
CREATE TRIGGER IF NOT EXISTS facility_resource_members_check_{statement.lower()}
BEFORE {statement} ON facility_resource_members
WHEN (SELECT kind FROM facility_resources WHERE resource_id = NEW.composite_id) IS NOT 'composite'
  OR (SELECT kind FROM facility_resources WHERE resource_id = NEW.member_id) IS NOT 'exclusive'
BEGIN
    SELECT RAISE(ABORT, 'invalid facility resource membership');
END;
"""


FACILITY_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS facilities (
    facility_id TEXT NOT NULL PRIMARY KEY CHECK (
        facility_id IN ('basketball', 'soccer', 'gym', 'pool', 'tennis', 'board_game_room')
    ),
    community_id TEXT NOT NULL CHECK (community_id = 'zrent-harbor'),
    label TEXT NOT NULL,
    timezone TEXT NOT NULL CHECK (timezone = 'America/New_York'),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    current_rule_version INTEGER NOT NULL CHECK (
        typeof(current_rule_version) = 'integer' AND current_rule_version >= 1
    ),
    FOREIGN KEY (facility_id, current_rule_version)
        REFERENCES facility_rule_versions(facility_id, rule_version) DEFERRABLE INITIALLY DEFERRED
);

CREATE INDEX IF NOT EXISTS idx_facilities_community_enabled
    ON facilities(community_id, enabled, facility_id);

CREATE TABLE IF NOT EXISTS facility_rule_versions (
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    rule_version INTEGER NOT NULL CHECK (typeof(rule_version) = 'integer' AND rule_version >= 1),
    opening_windows_json TEXT NOT NULL CHECK (json_valid(opening_windows_json)),
    allowed_durations_json TEXT NOT NULL CHECK (json_valid(allowed_durations_json)),
    resource_rules_json TEXT NOT NULL CHECK (json_valid(resource_rules_json)),
    effective_at TEXT NOT NULL CHECK ({utc_timestamp_check("effective_at")}),
    created_at TEXT NOT NULL CHECK ({utc_timestamp_check("created_at")}),
    PRIMARY KEY (facility_id, rule_version)
);

CREATE INDEX IF NOT EXISTS idx_facility_rules_effective
    ON facility_rule_versions(facility_id, effective_at);

CREATE TRIGGER IF NOT EXISTS facility_rules_no_replace
BEFORE INSERT ON facility_rule_versions
WHEN EXISTS (
    SELECT 1 FROM facility_rule_versions
    WHERE facility_id = NEW.facility_id AND rule_version = NEW.rule_version
)
BEGIN
    SELECT RAISE(ABORT, 'facility rule versions are immutable');
END;

CREATE TRIGGER IF NOT EXISTS facility_rules_no_update
BEFORE UPDATE ON facility_rule_versions
BEGIN
    SELECT RAISE(ABORT, 'facility rule versions are immutable');
END;

CREATE TRIGGER IF NOT EXISTS facility_rules_no_delete
BEFORE DELETE ON facility_rule_versions
BEGIN
    SELECT RAISE(ABORT, 'facility rule versions are immutable');
END;

{RESOURCE_TABLE_SQL}
{MEMBER_TABLE_SQL}
{"".join(RESOURCE_INDEX_SQL)}
CREATE TABLE IF NOT EXISTS facility_slots (
    resource_id TEXT NOT NULL REFERENCES facility_resources(resource_id),
    slot_start_utc TEXT NOT NULL CHECK ({_utc_hour("slot_start_utc")}),
    slot_end_utc TEXT NOT NULL CHECK ({_utc_hour("slot_end_utc")}),
    timezone TEXT NOT NULL CHECK (timezone = 'America/New_York'),
    PRIMARY KEY (resource_id, slot_start_utc),
    CHECK (slot_end_utc > slot_start_utc AND unixepoch(slot_end_utc) - unixepoch(slot_start_utc) = 3600)
);

CREATE INDEX IF NOT EXISTS idx_facility_slots_start_resource
    ON facility_slots(slot_start_utc, resource_id);

{RESOURCE_KIND_TRIGGER_SQL}
CREATE TABLE IF NOT EXISTS facility_blackouts (
    blackout_id TEXT NOT NULL PRIMARY KEY,
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    resource_id TEXT,
    start_utc TEXT NOT NULL CHECK ({_utc_hour("start_utc")}),
    end_utc TEXT NOT NULL CHECK ({_utc_hour("end_utc")}),
    status TEXT NOT NULL CHECK (status IN ('active', 'lifted')),
    version INTEGER NOT NULL CHECK (typeof(version) = 'integer' AND version >= 1),
    rule_version INTEGER NOT NULL CHECK (typeof(rule_version) = 'integer' AND rule_version >= 1),
    created_at TEXT NOT NULL CHECK ({utc_timestamp_check("created_at")}),
    updated_at TEXT NOT NULL CHECK ({utc_timestamp_check("updated_at")}),
    CHECK (end_utc > start_utc),
    FOREIGN KEY (facility_id, resource_id) REFERENCES facility_resources(facility_id, resource_id),
    FOREIGN KEY (facility_id, rule_version)
        REFERENCES facility_rule_versions(facility_id, rule_version)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_facility_blackouts_active_interval
    ON facility_blackouts(facility_id, coalesce(resource_id, ''), start_utc, end_utc)
    WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_facility_blackouts_facility_status_start_end
    ON facility_blackouts(facility_id, status, start_utc, end_utc);
CREATE INDEX IF NOT EXISTS idx_facility_blackouts_resource_status_start
    ON facility_blackouts(resource_id, status, start_utc);

CREATE TABLE IF NOT EXISTS facility_slot_offers (
    offer_id TEXT NOT NULL PRIMARY KEY,
    query_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    selected_resource_id TEXT NOT NULL,
    atomic_resource_ids_json TEXT NOT NULL CHECK (json_valid(atomic_resource_ids_json)),
    start_utc TEXT NOT NULL CHECK ({_utc_hour("start_utc")}),
    end_utc TEXT NOT NULL CHECK ({_utc_hour("end_utc")}),
    timezone TEXT NOT NULL CHECK (timezone = 'America/New_York'),
    checked_at TEXT NOT NULL CHECK ({utc_timestamp_check("checked_at")}),
    expires_at TEXT NOT NULL CHECK ({utc_timestamp_check("expires_at")}),
    quantity INTEGER NOT NULL CHECK (quantity = 1),
    remaining_snapshot INTEGER NOT NULL CHECK (typeof(remaining_snapshot) = 'integer' AND remaining_snapshot > 0),
    rule_version INTEGER NOT NULL CHECK (typeof(rule_version) = 'integer' AND rule_version >= 1),
    CHECK (end_utc > start_utc AND expires_at > checked_at),
    UNIQUE (query_id, selected_resource_id, start_utc, end_utc),
    FOREIGN KEY (facility_id, selected_resource_id) REFERENCES facility_resources(facility_id, resource_id),
    FOREIGN KEY (facility_id, rule_version) REFERENCES facility_rule_versions(facility_id, rule_version)
);

CREATE INDEX IF NOT EXISTS idx_facility_slot_offers_owner_expires
    ON facility_slot_offers(owner_user_id, expires_at);
CREATE INDEX IF NOT EXISTS idx_facility_slot_offers_expires
    ON facility_slot_offers(expires_at);

CREATE TRIGGER IF NOT EXISTS facility_slot_offers_no_replace
BEFORE INSERT ON facility_slot_offers
WHEN EXISTS (
    SELECT 1 FROM facility_slot_offers
    WHERE offer_id = NEW.offer_id OR (
        query_id = NEW.query_id AND selected_resource_id = NEW.selected_resource_id
        AND start_utc = NEW.start_utc AND end_utc = NEW.end_utc
    )
)
BEGIN
    SELECT RAISE(ABORT, 'facility slot offers are immutable');
END;

CREATE TRIGGER IF NOT EXISTS facility_slot_offers_no_update
BEFORE UPDATE ON facility_slot_offers
BEGIN
    SELECT RAISE(ABORT, 'facility slot offers are immutable');
END;

CREATE TRIGGER IF NOT EXISTS facility_slot_offers_no_delete
BEFORE DELETE ON facility_slot_offers
BEGIN
    SELECT RAISE(ABORT, 'facility slot offers are immutable');
END;

CREATE TRIGGER IF NOT EXISTS facility_request_target_immutable
BEFORE UPDATE OF action, target_json ON requests
WHEN OLD.action = 'facility_booking'
  AND (NEW.action IS NOT OLD.action OR NEW.target_json IS NOT OLD.target_json)
BEGIN
    SELECT RAISE(ABORT, 'facility booking request targets are immutable');
END;


CREATE TRIGGER IF NOT EXISTS facility_booking_change_snapshot_immutable
BEFORE UPDATE OF action, target_json, policy_snapshot_json ON requests
WHEN OLD.action IN ('facility_cancel', 'facility_reschedule')
  AND (NEW.action IS NOT OLD.action OR NEW.target_json IS NOT OLD.target_json
       OR NEW.policy_snapshot_json IS NOT OLD.policy_snapshot_json)
BEGIN
    SELECT RAISE(ABORT, 'facility booking change snapshots are immutable');
END;


CREATE TABLE IF NOT EXISTS facility_bookings (
    booking_id TEXT NOT NULL PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE REFERENCES requests(request_id),
    user_id TEXT NOT NULL,
    facility_id TEXT NOT NULL,
    selected_resource_id TEXT NOT NULL,
    atomic_resource_ids_json TEXT NOT NULL CHECK (json_valid(atomic_resource_ids_json)),
    start_utc TEXT NOT NULL CHECK ({_utc_hour("start_utc")}),
    end_utc TEXT NOT NULL CHECK ({_utc_hour("end_utc")}),
    timezone TEXT NOT NULL CHECK (timezone = 'America/New_York'),
    status TEXT NOT NULL CHECK (status IN ('confirmed', 'cancelled', 'superseded', 'completed')),
    quantity INTEGER NOT NULL CHECK (quantity = 1),
    version INTEGER NOT NULL CHECK (typeof(version) = 'integer' AND version >= 1),
    rule_version INTEGER NOT NULL CHECK (typeof(rule_version) = 'integer' AND rule_version >= 1),
    supersedes_booking_id TEXT UNIQUE REFERENCES facility_bookings(booking_id),
    created_at TEXT NOT NULL CHECK ({utc_timestamp_check("created_at")}),
    updated_at TEXT NOT NULL CHECK ({utc_timestamp_check("updated_at")}),
    CHECK (end_utc > start_utc),
    FOREIGN KEY (facility_id, selected_resource_id) REFERENCES facility_resources(facility_id, resource_id),
    FOREIGN KEY (facility_id, rule_version) REFERENCES facility_rule_versions(facility_id, rule_version)
);
CREATE INDEX IF NOT EXISTS idx_facility_bookings_user_updated
    ON facility_bookings(user_id, updated_at, booking_id);
CREATE INDEX IF NOT EXISTS idx_facility_bookings_status_end ON facility_bookings(status, end_utc);
CREATE INDEX IF NOT EXISTS idx_facility_bookings_facility_start ON facility_bookings(facility_id, start_utc);

CREATE TABLE IF NOT EXISTS facility_booking_residence_links (
    booking_id TEXT NOT NULL PRIMARY KEY REFERENCES facility_bookings(booking_id),
    issue_id TEXT NOT NULL REFERENCES credential_issues(issue_id),
    occupancy_id TEXT NOT NULL REFERENCES occupancies(occupancy_id),
    established_at TEXT NOT NULL CHECK ({utc_timestamp_check("established_at")})
);
CREATE INDEX IF NOT EXISTS idx_facility_booking_residence_occupancy
    ON facility_booking_residence_links(occupancy_id, booking_id);
CREATE INDEX IF NOT EXISTS idx_facility_booking_residence_issue
    ON facility_booking_residence_links(issue_id, booking_id);

-- Resolve the exact finalized registration through the existing receipt and
-- authenticated submission, without storing a second holder locator.
CREATE TABLE IF NOT EXISTS facility_verified_residence_links (
    issue_id TEXT NOT NULL PRIMARY KEY REFERENCES credential_issues(issue_id),
    occupancy_id TEXT NOT NULL REFERENCES occupancies(occupancy_id),
    user_id TEXT NOT NULL,
    occupancy_version INTEGER NOT NULL CHECK (occupancy_version >= 1),
    validated_at TEXT NOT NULL CHECK ({utc_timestamp_check("validated_at")})
);
CREATE INDEX IF NOT EXISTS idx_facility_verified_residence_occupancy
    ON facility_verified_residence_links(occupancy_id, user_id);

CREATE TABLE IF NOT EXISTS facility_booking_user_slots (
    user_id TEXT NOT NULL,
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    slot_start_utc TEXT NOT NULL CHECK ({_utc_hour("slot_start_utc")}),
    booking_id TEXT NOT NULL REFERENCES facility_bookings(booking_id),
    PRIMARY KEY (user_id, facility_id, slot_start_utc)
);
CREATE INDEX IF NOT EXISTS idx_facility_booking_user_slots_booking ON facility_booking_user_slots(booking_id);

CREATE TABLE IF NOT EXISTS facility_exclusive_allocations (
    resource_id TEXT NOT NULL,
    slot_start_utc TEXT NOT NULL CHECK ({_utc_hour("slot_start_utc")}),
    booking_id TEXT NOT NULL REFERENCES facility_bookings(booking_id),
    PRIMARY KEY (resource_id, slot_start_utc),
    FOREIGN KEY (resource_id, slot_start_utc) REFERENCES facility_slots(resource_id, slot_start_utc)
);
CREATE INDEX IF NOT EXISTS idx_facility_exclusive_allocations_booking ON facility_exclusive_allocations(booking_id);

CREATE TABLE IF NOT EXISTS facility_capacity_slots (
    resource_id TEXT NOT NULL,
    slot_start_utc TEXT NOT NULL CHECK ({_utc_hour("slot_start_utc")}),
    capacity INTEGER NOT NULL CHECK (typeof(capacity) = 'integer' AND capacity >= 1),
    reserved INTEGER NOT NULL CHECK (typeof(reserved) = 'integer' AND reserved BETWEEN 0 AND capacity),
    rule_version INTEGER NOT NULL CHECK (typeof(rule_version) = 'integer' AND rule_version >= 1),
    PRIMARY KEY (resource_id, slot_start_utc),
    FOREIGN KEY (resource_id, slot_start_utc) REFERENCES facility_slots(resource_id, slot_start_utc)
);

CREATE TABLE IF NOT EXISTS facility_capacity_allocations (
    resource_id TEXT NOT NULL,
    slot_start_utc TEXT NOT NULL CHECK ({_utc_hour("slot_start_utc")}),
    booking_id TEXT NOT NULL REFERENCES facility_bookings(booking_id),
    quantity INTEGER NOT NULL CHECK (quantity = 1),
    PRIMARY KEY (resource_id, slot_start_utc, booking_id),
    FOREIGN KEY (resource_id, slot_start_utc) REFERENCES facility_capacity_slots(resource_id, slot_start_utc)
);
CREATE INDEX IF NOT EXISTS idx_facility_capacity_allocations_booking ON facility_capacity_allocations(booking_id);

CREATE TABLE IF NOT EXISTS facility_calendar_projections (
    resource_id TEXT NOT NULL,
    slot_start_utc TEXT NOT NULL CHECK ({_utc_hour("slot_start_utc")}),
    event_id TEXT NOT NULL UNIQUE,
    updated_at TEXT NOT NULL CHECK ({utc_timestamp_check("updated_at")}),
    desired_version INTEGER NOT NULL CHECK (typeof(desired_version) = 'integer' AND desired_version >= 1),
    applied_version INTEGER NOT NULL CHECK (typeof(applied_version) = 'integer'
        AND applied_version BETWEEN 0 AND desired_version),
    external_etag TEXT,
    last_error_code TEXT,
    PRIMARY KEY (resource_id, slot_start_utc),
    FOREIGN KEY (resource_id, slot_start_utc) REFERENCES facility_slots(resource_id, slot_start_utc)
);
CREATE INDEX IF NOT EXISTS idx_facility_calendar_projections_updated
    ON facility_calendar_projections(updated_at, resource_id);

CREATE TABLE IF NOT EXISTS facility_calendar_sync_jobs (
    job_id TEXT NOT NULL PRIMARY KEY,
    resource_id TEXT NOT NULL,
    slot_start_utc TEXT NOT NULL CHECK ({_utc_hour("slot_start_utc")}),
    event_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'running', 'reconciling', 'retrying', 'synced', 'failed', 'superseded')
    ),
    next_retry_at TEXT NOT NULL CHECK ({utc_timestamp_check("next_retry_at")}),
    created_at TEXT NOT NULL CHECK ({utc_timestamp_check("created_at")}),
    updated_at TEXT NOT NULL CHECK ({utc_timestamp_check("updated_at")}),
    projection_version INTEGER NOT NULL CHECK (typeof(projection_version) = 'integer' AND projection_version >= 1),
    attempts INTEGER NOT NULL CHECK (typeof(attempts) = 'integer' AND attempts >= 0),
    dispatch_id TEXT,
    lease_until TEXT CHECK (lease_until IS NULL OR ({utc_timestamp_check("lease_until")})),
    dispatched_at TEXT CHECK (dispatched_at IS NULL OR ({utc_timestamp_check("dispatched_at")})),
    last_error_code TEXT,
    UNIQUE (resource_id, slot_start_utc, projection_version),
    FOREIGN KEY (resource_id, slot_start_utc) REFERENCES facility_calendar_projections(resource_id, slot_start_utc)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_facility_calendar_sync_jobs_active
    ON facility_calendar_sync_jobs(resource_id, slot_start_utc) WHERE status IN ('running', 'reconciling');
CREATE INDEX IF NOT EXISTS idx_facility_calendar_sync_jobs_retry
    ON facility_calendar_sync_jobs(status, next_retry_at, job_id);

CREATE TABLE IF NOT EXISTS facility_calendar_sync_links (
    request_id TEXT NOT NULL REFERENCES requests(request_id),
    resource_id TEXT NOT NULL,
    slot_start_utc TEXT NOT NULL CHECK ({_utc_hour("slot_start_utc")}),
    min_projection_version INTEGER NOT NULL CHECK (typeof(min_projection_version) = 'integer' AND min_projection_version >= 1),
    booking_id TEXT NOT NULL REFERENCES facility_bookings(booking_id),
    booking_version INTEGER NOT NULL CHECK (typeof(booking_version) = 'integer' AND booking_version >= 1),
    PRIMARY KEY (request_id, resource_id, slot_start_utc, booking_id, booking_version),
    FOREIGN KEY (resource_id, slot_start_utc, min_projection_version)
        REFERENCES facility_calendar_sync_jobs(resource_id, slot_start_utc, projection_version)
);
CREATE INDEX IF NOT EXISTS idx_facility_calendar_sync_links_booking
    ON facility_calendar_sync_links(booking_id, booking_version);
CREATE INDEX IF NOT EXISTS idx_facility_calendar_sync_links_projection
    ON facility_calendar_sync_links(resource_id, slot_start_utc, min_projection_version);

CREATE TABLE IF NOT EXISTS facility_runtime_drafts (
    run_id TEXT NOT NULL PRIMARY KEY REFERENCES conversation_runs(run_id),
    operation_id TEXT NOT NULL UNIQUE,
    offer_id TEXT NOT NULL,
    assistant_step_id TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 2),
    rejected INTEGER NOT NULL DEFAULT 0 CHECK (rejected IN (0, 1))
);
"""

for statement in ("INSERT", "UPDATE"):
    FACILITY_SCHEMA_SQL += f"""
{member_check_sql(statement)}
CREATE TRIGGER IF NOT EXISTS facility_slots_check_{statement.lower()}
BEFORE {statement} ON facility_slots
WHEN (SELECT kind FROM facility_resources WHERE resource_id = NEW.resource_id)
    NOT IN ('exclusive', 'capacity')
BEGIN
    SELECT RAISE(ABORT, 'facility slots require an atomic resource');
END;
"""


def needs_facility_resource_migration(conn: sqlite3.Connection) -> bool:
    table = conn.execute("SELECT sql FROM sqlite_schema WHERE name = 'facility_resources'").fetchone()
    return table is not None and "facility_soccer_calendar_required" not in table[0]


def migrate_facility_resources(conn: sqlite3.Connection) -> None:
    """Backfill the soccer binding and tighten its check, retaining dependent rows."""
    if not needs_facility_resource_migration(conn):
        return
    # This schema-only connection validates foreign keys before committing.
    # Legacy rename keeps dependent FK and trigger references on the original names.
    conn.execute("PRAGMA legacy_alter_table = ON")
    conn.execute("ALTER TABLE facility_resource_members RENAME TO facility_resource_members_d4")
    conn.execute("ALTER TABLE facility_resources RENAME TO facility_resources_d4")
    conn.execute(RESOURCE_TABLE_SQL)
    conn.execute(MEMBER_TABLE_SQL)
    conn.execute("""
        INSERT INTO facility_resources (resource_id, facility_id, kind, label, calendar_id, capacity, enabled)
        SELECT resource_id, facility_id, kind, label,
               CASE WHEN resource_id = 'soccer-field-1' THEN coalesce(nullif(calendar_id, ''), ?) ELSE calendar_id END,
               capacity, enabled FROM facility_resources_d4
    """, (SOCCER_CALENDAR_ID,))
    conn.execute("""
        INSERT INTO facility_resource_members (facility_id, composite_id, member_id)
        SELECT facility_id, composite_id, member_id FROM facility_resource_members_d4
    """)
    conn.execute("DROP TABLE facility_resource_members_d4")
    conn.execute("DROP TABLE facility_resources_d4")
    for statement in (*RESOURCE_INDEX_SQL, RESOURCE_KIND_TRIGGER_SQL,
                      member_check_sql("INSERT"), member_check_sql("UPDATE")):
        conn.execute(statement)


def seed_soccer(conn: sqlite3.Connection) -> None:
    """Seed inside the caller's transaction so the current-rule FK can be deferred."""
    conn.execute("""
        INSERT INTO facilities (facility_id, community_id, label, timezone, enabled, current_rule_version)
        VALUES ('soccer', 'zrent-harbor', '足球场', 'America/New_York', 1, 1)
        ON CONFLICT (facility_id) DO NOTHING
    """)
    conn.execute("""
        INSERT INTO facility_rule_versions (
            facility_id, rule_version, opening_windows_json, allowed_durations_json,
            resource_rules_json, effective_at, created_at
        )
        SELECT 'soccer', 1, '[{"startLocal":"09:00","endLocal":"21:00"}]', '[60]',
               '{"soccer-field-1":{"kind":"exclusive","capacity":1}}',
               strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        WHERE NOT EXISTS (
            SELECT 1 FROM facility_rule_versions WHERE facility_id = 'soccer' AND rule_version = 1
        )
    """)
    conn.execute("""
        INSERT INTO facility_resources (resource_id, facility_id, kind, label, calendar_id, capacity, enabled)
        VALUES ('soccer-field-1', 'soccer', 'exclusive', '足球场', ?, 1, 1)
        ON CONFLICT (resource_id) DO NOTHING
    """, (SOCCER_CALENDAR_ID,))


def seed_remaining_facilities(conn: sqlite3.Connection) -> None:
    basketball_groups = {
        f"basketball-full-{court}": [f"basketball-{court}-{side}" for side in ("left", "right")]
        for court in (1, 2)
    }
    basketball = [
        (member, "exclusive", f"篮球场 {court} 号半场 {side}", 1)
        for court, members in enumerate(basketball_groups.values(), start=1)
        for side, member in zip(("左", "右"), members)
    ] + [(group, "composite", f"篮球场 {court} 号全场", 0)
         for court, group in enumerate(basketball_groups, start=1)]
    seeds = (
        ("basketball", "篮球场", "09:00", "21:00", [60], basketball),
        ("gym", "健身房", "00:00", "24:00", [60], [("gym-pool-1", "capacity", "健身房", 15)]),
        ("pool", "游泳池", "10:00", "20:00", [60], [("pool-lane-access-1", "capacity", "游泳池", 30)]),
        ("tennis", "网球场", "10:00", "20:00", [60], [
            ("tennis-court-1", "exclusive", "网球场 1 号", 1),
            ("tennis-court-2", "exclusive", "网球场 2 号", 1),
        ]),
        ("board_game_room", "棋牌室", "00:00", "24:00", [60, 120], [
            ("board-game-room-1", "exclusive", "棋牌室", 1),
        ]),
    )
    for facility, label, opens, closes, durations, resources in seeds:
        conn.execute("""
            INSERT INTO facilities (facility_id, community_id, label, timezone, enabled, current_rule_version)
            VALUES (?, 'zrent-harbor', ?, 'America/New_York', 1, 1)
            ON CONFLICT (facility_id) DO NOTHING
        """, (facility, label))
        conn.execute("""
            INSERT INTO facility_rule_versions (
                facility_id, rule_version, opening_windows_json, allowed_durations_json,
                resource_rules_json, effective_at, created_at
            )
            SELECT ?, 1, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE NOT EXISTS (
                SELECT 1 FROM facility_rule_versions WHERE facility_id = ? AND rule_version = 1
            )
        """, (facility, json.dumps([{"startLocal": opens, "endLocal": closes}]), json.dumps(durations),
              json.dumps({rid: {"kind": kind, "capacity": cap} for rid, kind, _, cap in resources}), facility))
        conn.executemany("""
            INSERT INTO facility_resources (resource_id, facility_id, kind, label, capacity, enabled)
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT (resource_id) DO NOTHING
        """, [(rid, facility, kind, label, cap) for rid, kind, label, cap in resources])

    for composite, members in basketball_groups.items():
        conn.executemany("""
            INSERT INTO facility_resource_members (facility_id, composite_id, member_id)
            VALUES ('basketball', ?, ?)
            ON CONFLICT (composite_id, member_id) DO NOTHING
        """, [(composite, member) for member in members])
        actual = conn.execute("""
            SELECT member_id FROM facility_resource_members WHERE composite_id = ? ORDER BY member_id
        """, (composite,)).fetchall()
        if [row[0] for row in actual] != members:
            raise RuntimeError("Each seeded basketball court requires its two exclusive halves.")
