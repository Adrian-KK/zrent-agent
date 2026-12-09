"""SQLite persistence layer with short transactional boundaries (BEGIN IMMEDIATE)."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator

from app.db.facility_access import ACCESS_SCHEMA_SQL
from app.db.facilities import (
    FACILITY_SCHEMA_SQL, migrate_facility_resources, needs_facility_resource_migration,
    seed_remaining_facilities, seed_soccer, utc_timestamp_check,
)
from app.payments.store import PAYMENT_SCHEMA_SQL
from app.issuer.claim_store import CLAIM_SCHEMA_SQL


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    runtime_session_id TEXT NOT NULL UNIQUE,
    agent_profile_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hidden_booking_history (
    request_id TEXT PRIMARY KEY REFERENCES requests(request_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversation_runs (
    run_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    client_message_id TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    wait_reason TEXT NOT NULL DEFAULT 'none',
    result_json TEXT,
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(conversation_id, client_message_id),
    FOREIGN KEY(conversation_id) REFERENCES conversations(conversation_id)
);

CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    conversation_id TEXT,
    agent_profile_id TEXT NOT NULL,
    action TEXT NOT NULL,
    target_json TEXT NOT NULL,
    policy_snapshot_json TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    proof_status TEXT NOT NULL,
    business_status TEXT NOT NULL,
    calendar_sync_status TEXT NOT NULL DEFAULT 'not_applicable',
    wait_reason TEXT NOT NULL,
    next_action TEXT NOT NULL,
    receipt_json TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_requests_user_updated
    ON requests(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS review_drafts (
    draft_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    community_id TEXT NOT NULL,
    body TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    version INTEGER NOT NULL,
    request_id TEXT NOT NULL UNIQUE,
    FOREIGN KEY(request_id) REFERENCES requests(request_id)
);

CREATE TABLE IF NOT EXISTS reviews (
    publication_seq INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    draft_id TEXT NOT NULL,
    draft_version INTEGER NOT NULL,
    community_id TEXT NOT NULL,
    body TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    UNIQUE(draft_id, draft_version),
    FOREIGN KEY(request_id) REFERENCES requests(request_id),
    FOREIGN KEY(draft_id) REFERENCES review_drafts(draft_id)
);

CREATE INDEX IF NOT EXISTS idx_reviews_community_published
    ON reviews(community_id, publication_seq DESC);

CREATE TABLE IF NOT EXISTS leases (
    lease_id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    room_id TEXT NOT NULL,
    holder_ref TEXT NOT NULL CHECK (length(trim(holder_ref)) > 0),
    status TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_leases_user ON leases(user_id);

CREATE TABLE IF NOT EXISTS occupancies (
    occupancy_id TEXT PRIMARY KEY,
    lease_id TEXT NOT NULL UNIQUE,
    version INTEGER NOT NULL DEFAULT 1,
    confirmed_at TEXT,
    FOREIGN KEY(lease_id) REFERENCES leases(lease_id)
);

CREATE TABLE IF NOT EXISTS credential_issues (
    issue_id TEXT PRIMARY KEY,
    occupancy_id TEXT NOT NULL UNIQUE,
    holder_ref TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(occupancy_id) REFERENCES occupancies(occupancy_id)
);

CREATE TABLE IF NOT EXISTS credential_issue_receipts (
    issue_id TEXT PRIMARY KEY,
    transaction_hash TEXT NOT NULL UNIQUE,
    registry_index INTEGER NOT NULL,
    registry_subindex INTEGER NOT NULL,
    valid_until TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY(issue_id) REFERENCES credential_issues(issue_id)
);

CREATE TABLE IF NOT EXISTS credential_issuance_submissions (
    transaction_hash TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL,
    building_id TEXT NOT NULL,
    holder_key_hash TEXT NOT NULL,
    registry_index INTEGER NOT NULL,
    registry_subindex INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    checked_at TEXT,
    FOREIGN KEY(issue_id) REFERENCES credential_issues(issue_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_pending_credential_submission
    ON credential_issuance_submissions(issue_id) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS credential_issuance_dispatches (
    issue_id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    FOREIGN KEY(issue_id) REFERENCES credential_issues(issue_id)
);

CREATE TABLE IF NOT EXISTS credential_issuance_replacements (
    replacement_id TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL REFERENCES credential_issues(issue_id),
    operation_id TEXT NOT NULL UNIQUE,
    holder_key_hash TEXT NOT NULL,
    commitment_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('awaiting_registration', 'pending', 'issued', 'rejected', 'expired')),
    transaction_hash TEXT UNIQUE,
    valid_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- At most one in-flight replacement and one issued replacement per original issue.
CREATE UNIQUE INDEX IF NOT EXISTS idx_inflight_credential_replacement
    ON credential_issuance_replacements(issue_id) WHERE status IN ('awaiting_registration', 'pending');

CREATE UNIQUE INDEX IF NOT EXISTS idx_issued_credential_replacement
    ON credential_issuance_replacements(issue_id) WHERE status = 'issued';

CREATE TABLE IF NOT EXISTS consents (
    consent_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    target_version INTEGER NOT NULL,
    content_version INTEGER,
    confirmed_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    FOREIGN KEY(request_id) REFERENCES requests(request_id)
);

CREATE TABLE IF NOT EXISTS proof_requests (
    proof_request_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    challenge TEXT NOT NULL UNIQUE,
    registry_index INTEGER NOT NULL,
    registry_subindex INTEGER NOT NULL DEFAULT 0,
    credential_type TEXT NOT NULL,
    statement_json TEXT NOT NULL,
    network TEXT NOT NULL,
    attempt_id TEXT,
    attempt_lease_until TEXT,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(request_id) REFERENCES requests(request_id)
);

CREATE TABLE IF NOT EXISTS operations (
    principal TEXT NOT NULL,
    action TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    resource_kind TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(principal, action, operation_id)
);

CREATE TABLE IF NOT EXISTS audit_events (
    event_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    request_id TEXT,
    operation_id TEXT,
    actor_type TEXT NOT NULL,
    event_type TEXT NOT NULL,
    rule_version TEXT,
    outcome TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

ADDED_COLUMNS = {
    "conversation_runs": {"reply_locale": "TEXT"},
    # Set just before an external mutation. A lease expiry with this marker permits only reconciliation.
    "facility_calendar_sync_jobs": {"write_fingerprint": "TEXT"},
    "consents": {"target_digest": "TEXT"},
    "proof_requests": {
        "registry_subindex": "INTEGER NOT NULL DEFAULT 0",
        "binding_digest": "TEXT",
        "attempt_operation_id": "TEXT",
        "attempt_request_version": (
            "INTEGER CHECK (attempt_request_version IS NULL OR "
            "(typeof(attempt_request_version) = 'integer' AND attempt_request_version > 0))"
        ),
    },
    "operations": {
        "result_json": "TEXT CHECK (result_json IS NULL OR json_valid(result_json))",
        "updated_at": f"TEXT CHECK (updated_at IS NULL OR ({utc_timestamp_check('updated_at')}))",
    },
    "occupancies": {
        "revoked_at": f"TEXT CHECK (revoked_at IS NULL OR ({utc_timestamp_check('revoked_at')}))",
    },
    "credential_issuance_submissions": {
        "registration_verified_at": "TEXT",
    },
    "credential_issuance_dispatches": {
        "signed_holder_key_hash": "TEXT",
        "signed_commitment_digest": "TEXT",
    },
    "wallet_credential_claims": {"bridge_operation_id": "TEXT"},
}


class Database:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise RuntimeError("SQLite foreign key enforcement is required")
            conn.execute("PRAGMA busy_timeout = 5000")
            if conn.execute("PRAGMA busy_timeout").fetchone()[0] != 5000:
                raise RuntimeError("SQLite busy timeout must be 5000 ms")
            return conn
        except Exception:
            conn.close()
            raise

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            rebuild_resources = needs_facility_resource_migration(conn)
            if rebuild_resources:
                conn.execute("PRAGMA foreign_keys = OFF")
            conn.executescript(
                "BEGIN IMMEDIATE;\n" + SCHEMA_SQL + PAYMENT_SCHEMA_SQL + FACILITY_SCHEMA_SQL + ACCESS_SCHEMA_SQL + CLAIM_SCHEMA_SQL
            )
            if rebuild_resources:
                migrate_facility_resources(conn)
            for table, additions in ADDED_COLUMNS.items():
                existing = {column["name"] for column in conn.execute(f"PRAGMA table_info({table})")}
                for column, definition in additions.items():
                    if column not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_operations_status_updated ON operations(status, updated_at)")
            seed_soccer(conn)
            seed_remaining_facilities(conn)
            if rebuild_resources and conn.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Facility migration failed foreign key validation.")
            conn.execute("COMMIT")
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
