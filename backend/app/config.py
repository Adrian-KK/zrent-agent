"""Centralized typed configuration for ZRent FastAPI backend."""
from pathlib import Path
from typing import Literal

from pydantic import Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ROOMS_PATH = REPO_ROOT / "demo" / "rooms.json"
STAGE_ONE_CONTRACT_VERSION = "2026-11-28.s1"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    zrent_db_path: str = str(REPO_ROOT / "backend" / "zrent_s1.db")
    zrent_rooms_path: str = str(DEFAULT_ROOMS_PATH)
    zrent_service_token: str = "zrent-dev-service-token-change-me"
    zrent_opencode_url: HttpUrl | None = None
    zrent_opencode_password: SecretStr | None = None
    zrent_run_timeout_seconds: int = Field(default=55, ge=1, le=120)
    zrent_property_service_token: SecretStr | None = None
    zrent_issuer_service_token: SecretStr | None = None
    zrent_issuer_bridge_url: HttpUrl | None = None
    zrent_issuer_bridge_token: SecretStr | None = None
    zrent_wallet_income_registry_index: int = Field(default=13235, ge=0, lt=2**63)
    zrent_public_demo_income_daily_limit: int = Field(default=0, ge=0, le=100)
    zrent_income_schema_url: str | None = None
    zrent_income_metadata_url: str | None = None
    zrent_residence_schema_url: str | None = None
    zrent_residence_metadata_url: str | None = None
    # Residence registry (new issuer 13234:0, replaces 13178:0 whose key is lost).
    # The original issuance tracker and the commitment-signing replacement flow
    # both read this; None disables Residence issuance.
    zrent_residence_registry_index: int | None = Field(default=13234, ge=0, lt=2**63)
    zrent_residence_registry_subindex: int = Field(default=0, ge=0, lt=2**63)
    # Commitment-proof signer (design docs/commitment-signing-design.md). The seed
    # is loaded only into memory, never logged or stored by the backend; the real
    # issuer key lives in the deployed backend's secure environment (env var or
    # seed file) and is set by the operator, never committed. The expected public
    # key defaults to the 13234 issuer key (public, on-chain) so a mismatched
    # seed is refused at startup instead of signing proofs the wallet rejects.
    zrent_commitment_signer_seed_hex: SecretStr | None = None
    zrent_commitment_signer_seed_file: Path | None = Field(default=None, repr=False)
    zrent_commitment_issuer_public_key: str | None = Field(
        default="e4b887bdd030a88e24ed26dc8683052b3fcd48dca5e0f177fe6f0bcaf957f58f",
        pattern=r"^[0-9a-fA-F]{64}$",
    )
    zrent_commitment_signer_enabled: bool = True
    zrent_concordium_verifier_url: str = "https://web3id-verifier.testnet.concordium.com/v0/verify"
    zrent_concordium_network: str = "testnet"
    zrent_income_registry_index: int = Field(default=13117, ge=0)
    zrent_enable_facilities: bool = False
    zrent_facility_local_schedule: bool = True
    zrent_facility_calendar_map: str = Field(
        default=(
            "soccer-field-1=c22f48c5008c85be467b3e68ca218b73055b3ec0dfd49039ec0dc0df8b5c6e09@group.calendar.google.com,"
            "gym-pool-1=226ea8ac99017aac7fa942e6f576b78d645943a0b35d87e09b4a602a5d7adfa0@group.calendar.google.com"
        ),
        repr=False,
    )
    zrent_calendar_agent_url: str = Field(default="http://127.0.0.1:8080/a2a", repr=False)
    zrent_calendar_agent_token: SecretStr | None = None
    zrent_facility_sync_worker: bool = False
    zrent_calendar_write_transport: Literal["mock", "google"] = "mock"
    zrent_calendar_write_credentials: Path | None = Field(default=None, repr=False)
    zrent_calendar_api_base: str = Field(default="https://www.googleapis.com/calendar/v3", repr=False)
    zrent_enable_site_access: bool = False
    zrent_access_rp_id: str | None = None
    zrent_access_origin: str | None = None
    zrent_access_gateway_token: SecretStr | None = None
    zrent_access_key_version: str | None = None
    zrent_access_keys: SecretStr | None = None
    zrent_access_terminals: SecretStr | None = None
    zrent_enable_payments: bool = False
    zrent_payment_recipient: str = "3bybdfgUt9QXP35kotmTnhb7wzQA255SepqqzUm4qmCFo1iGpK"
    zrent_challenge_ttl_seconds: int = 600
    zrent_request_ttl_seconds: int = 1800
    zrent_probing_max_distinct_rooms_per_hour: int = 10
    zrent_agent_badge_mode: Literal["active", "revoked", "card_hash_mismatch", "registry_unavailable"] = "active"
    zrent_default_agent_profile_id: str = "zrent-agent-v1"
    zrent_agent_registry_index: int | None = Field(default=None, ge=0, lt=2**64)
    zrent_agent_registry_subindex: int = Field(default=0, ge=0, lt=2**64)
    zrent_agent_registry_token_id: int | None = Field(default=None, ge=0, lt=2**64)
    zrent_agent_registry_contract_name: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_]{1,92}$")
    zrent_agent_operator_account_hex: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    zrent_agent_card_url: str | None = None
    zrent_contract_version: str = STAGE_ONE_CONTRACT_VERSION
    zrent_cors_origins: str = (
        "http://localhost:5173,http://127.0.0.1:5173,"
        "http://localhost:3000,http://127.0.0.1:3000"
    )

    @field_validator("zrent_issuer_service_token")
    @classmethod
    def resolve_issuer_service_token(cls, token: SecretStr | None) -> SecretStr | None:
        # App Service can leave an unresolved Key Vault reference in the environment.
        if token is not None:
            value = token.get_secret_value().strip()
            if not value or value.lower().startswith("@microsoft.keyvault("):
                return None
        return token

    @property
    def residence_issuer_tracking_enabled(self) -> bool:
        token = self.zrent_issuer_service_token
        return (
            self.zrent_concordium_network == "testnet"
            and token is not None and bool(token.get_secret_value())
            and self.zrent_residence_registry_index is not None
        )

    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.zrent_cors_origins.split(",") if o.strip()]
