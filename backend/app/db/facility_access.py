"""Additive SQLite schema for online facility access."""

from app.db.facilities import utc_timestamp_check


def _time(column: str, *, optional: bool = False) -> str:
    check = utc_timestamp_check(column)
    return f"CHECK ({column} IS NULL OR ({check}))" if optional else f"CHECK ({check})"


ACCESS_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS facility_access_terminals (
    terminal_id TEXT NOT NULL PRIMARY KEY,
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    version INTEGER NOT NULL CHECK (version >= 1)
);
CREATE INDEX IF NOT EXISTS idx_access_terminals_facility ON facility_access_terminals(facility_id, enabled);

CREATE TABLE IF NOT EXISTS facility_passkey_accounts (
    user_id TEXT NOT NULL,
    rp_id TEXT NOT NULL,
    user_handle BLOB NOT NULL CHECK (typeof(user_handle) = 'blob' AND length(user_handle) = 32),
    PRIMARY KEY (user_id, rp_id),
    UNIQUE (rp_id, user_handle)
);
CREATE TABLE IF NOT EXISTS facility_passkey_registration_challenges (
    registration_id TEXT NOT NULL PRIMARY KEY,
    user_id TEXT NOT NULL,
    rp_id TEXT NOT NULL,
    origin TEXT NOT NULL,
    challenge TEXT NOT NULL UNIQUE,
    excluded_passkey_ids_json TEXT NOT NULL CHECK (json_valid(excluded_passkey_ids_json)),
    created_at TEXT NOT NULL {_time("created_at")},
    expires_at TEXT NOT NULL {_time("expires_at")} CHECK (expires_at > created_at),
    consumed_at TEXT {_time("consumed_at", optional=True)},
    FOREIGN KEY (user_id, rp_id) REFERENCES facility_passkey_accounts(user_id, rp_id)
);
CREATE INDEX IF NOT EXISTS idx_passkey_registration_user_expiry
    ON facility_passkey_registration_challenges(user_id, expires_at);

CREATE TABLE IF NOT EXISTS facility_passkeys (
    passkey_id TEXT NOT NULL PRIMARY KEY,
    user_id TEXT NOT NULL,
    rp_id TEXT NOT NULL,
    webauthn_credential_id BLOB NOT NULL CHECK (typeof(webauthn_credential_id) = 'blob'),
    cose_public_key BLOB NOT NULL CHECK (typeof(cose_public_key) = 'blob'),
    sign_count INTEGER NOT NULL CHECK (sign_count >= 0),
    created_at TEXT NOT NULL {_time("created_at")},
    revoked_at TEXT {_time("revoked_at", optional=True)},
    last_used_at TEXT {_time("last_used_at", optional=True)},
    UNIQUE (rp_id, webauthn_credential_id),
    FOREIGN KEY (user_id, rp_id) REFERENCES facility_passkey_accounts(user_id, rp_id)
);
CREATE INDEX IF NOT EXISTS idx_passkeys_user_rp_revoked ON facility_passkeys(user_id, rp_id, revoked_at);

CREATE TABLE IF NOT EXISTS facility_terminal_challenges (
    terminal_challenge_id TEXT NOT NULL PRIMARY KEY,
    terminal_id TEXT NOT NULL REFERENCES facility_access_terminals(terminal_id),
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    term_version INTEGER NOT NULL CHECK (term_version >= 1),
    nonce_digest TEXT NOT NULL UNIQUE,
    nonce_key_version TEXT NOT NULL CHECK (nonce_key_version <> ''),
    created_at TEXT NOT NULL {_time("created_at")},
    expires_at TEXT NOT NULL {_time("expires_at")}
        CHECK (expires_at IS strftime('%Y-%m-%dT%H:%M:%fZ', created_at, '+60 seconds')),
    consumed_at TEXT {_time("consumed_at", optional=True)}
);
CREATE INDEX IF NOT EXISTS idx_terminal_challenges_owner
    ON facility_terminal_challenges(terminal_id, expires_at);

CREATE TABLE IF NOT EXISTS facility_entry_challenges (
    entry_challenge_id TEXT NOT NULL PRIMARY KEY,
    terminal_challenge_id TEXT NOT NULL REFERENCES facility_terminal_challenges(terminal_challenge_id),
    booking_id TEXT NOT NULL REFERENCES facility_bookings(booking_id),
    booking_version INTEGER NOT NULL CHECK (booking_version >= 1),
    user_id TEXT NOT NULL,
    rp_id TEXT NOT NULL,
    origin TEXT NOT NULL,
    passkey_ids_json TEXT NOT NULL CHECK (json_valid(passkey_ids_json)),
    issue_id TEXT NOT NULL REFERENCES credential_issues(issue_id),
    occupancy_id TEXT NOT NULL REFERENCES occupancies(occupancy_id),
    occupancy_version INTEGER NOT NULL CHECK (occupancy_version >= 1),
    challenge_digest TEXT NOT NULL UNIQUE,
    challenge_key_version TEXT NOT NULL CHECK (challenge_key_version <> ''),
    created_at TEXT NOT NULL {_time("created_at")},
    expires_at TEXT NOT NULL {_time("expires_at")} CHECK (expires_at > created_at),
    consumed_at TEXT {_time("consumed_at", optional=True)},
    invalidated_at TEXT {_time("invalidated_at", optional=True)},
    FOREIGN KEY (user_id, rp_id) REFERENCES facility_passkey_accounts(user_id, rp_id)
);
CREATE INDEX IF NOT EXISTS idx_entry_challenges_booking
    ON facility_entry_challenges(booking_id, booking_version, expires_at);
CREATE INDEX IF NOT EXISTS idx_entry_challenges_parent
    ON facility_entry_challenges(terminal_challenge_id, expires_at);

CREATE TABLE IF NOT EXISTS facility_entry_events (
    entry_event_id TEXT NOT NULL PRIMARY KEY,
    terminal_challenge_id TEXT NOT NULL UNIQUE REFERENCES facility_terminal_challenges(terminal_challenge_id),
    entry_challenge_id TEXT NOT NULL UNIQUE REFERENCES facility_entry_challenges(entry_challenge_id),
    booking_id TEXT NOT NULL UNIQUE REFERENCES facility_bookings(booking_id),
    booking_version INTEGER NOT NULL CHECK (booking_version >= 1),
    facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
    start_utc TEXT NOT NULL {_time("start_utc")},
    end_utc TEXT NOT NULL {_time("end_utc")} CHECK (end_utc > start_utc),
    decided_at TEXT NOT NULL {_time("decided_at")},
    outcome TEXT NOT NULL CHECK (outcome = 'allowed')
);
CREATE INDEX IF NOT EXISTS idx_entry_events_facility ON facility_entry_events(facility_id, decided_at);
"""
