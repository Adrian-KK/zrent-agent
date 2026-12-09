CLAIM_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS wallet_credential_invitations (
    token_digest TEXT PRIMARY KEY, user_id TEXT NOT NULL, wallet_account TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('income','residence')), scope TEXT NOT NULL,
    expires_at TEXT NOT NULL, used_claim_id TEXT
);
CREATE TABLE IF NOT EXISTS wallet_credential_claims (
    claim_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, wallet_account TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('income','residence')), scope TEXT NOT NULL,
    registry_index INTEGER NOT NULL, registry_subindex INTEGER NOT NULL DEFAULT 0,
    issue_id TEXT, building_id TEXT, created_at TEXT NOT NULL,
    valid_from TEXT NOT NULL, valid_until TEXT NOT NULL, invitation_required INTEGER NOT NULL,
    authorized_at TEXT, holder_key_hash TEXT, transaction_hash TEXT UNIQUE,
    wallet_saved_at TEXT, registration_verified_at TEXT, rejected_at TEXT,
    UNIQUE(user_id, wallet_account, scope)
);
DROP INDEX IF EXISTS wallet_income_once;
CREATE UNIQUE INDEX IF NOT EXISTS wallet_income_per_registry
    ON wallet_credential_claims(wallet_account,registry_index,registry_subindex)
    WHERE kind='income' AND authorized_at IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS wallet_residence_once ON wallet_credential_claims(issue_id)
    WHERE issue_id IS NOT NULL AND authorized_at IS NOT NULL;
"""
