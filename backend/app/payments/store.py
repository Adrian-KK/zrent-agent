"""SQLite constraints and the occupancy gate for rent payments."""

import sqlite3


PAYMENT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS payments (
    payment_id TEXT PRIMARY KEY,
    lease_id TEXT NOT NULL REFERENCES leases(lease_id),
    request_id TEXT NOT NULL REFERENCES requests(request_id),
    user_id TEXT NOT NULL,
    room_id TEXT NOT NULL,
    billing_month TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    amount_micro_ccd INTEGER NOT NULL CHECK (amount_micro_ccd > 0),
    recipient TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'failed', 'cancelled')),
    transaction_hash TEXT,
    payer_address TEXT,
    failure_code TEXT,
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    UNIQUE (user_id, idempotency_key)
);

CREATE UNIQUE INDEX IF NOT EXISTS payments_one_active_per_month
    ON payments (lease_id, billing_month) WHERE status IN ('pending', 'confirmed');
CREATE UNIQUE INDEX IF NOT EXISTS payments_one_receipt_per_transaction
    ON payments (transaction_hash) WHERE status = 'confirmed';
CREATE INDEX IF NOT EXISTS payments_by_lease ON payments (lease_id, created_at);
"""


def has_confirmed_payment(conn: sqlite3.Connection, lease_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM payments WHERE lease_id = ? AND status = 'confirmed' LIMIT 1",
        (lease_id,),
    ).fetchone() is not None
