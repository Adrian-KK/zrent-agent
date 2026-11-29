"""SQLite persistence layer with short transactional boundaries (BEGIN IMMEDIATE)."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    runtime_session_id TEXT NOT NULL UNIQUE,
    agent_profile_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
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


class Database:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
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
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
