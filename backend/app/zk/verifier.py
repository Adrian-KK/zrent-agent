"""Two-layer ZK verification: Concordium testnet verifier + ZRent business assertions."""
import hashlib
import re
from dataclasses import dataclass
from typing import Any, Protocol
import httpx


# Current Residence registry (13234:0, new issuer replacing 13178:0). Kept for
# reference; the live registry index comes from Settings
# (zrent_residence_registry_index). Previously 13130, then 13178 (key lost).
RESIDENCE_REGISTRY_INDEX = 13234
RESIDENCE_CREDENTIAL_TYPE = "Residence"
INCOME_CREDENTIAL_TYPE = "SimulatedMonthlyIncome"
INCOME_UPPER_BOUND = 1_000_000


def build_income_policy(
    minimum_monthly_income: int, *, registry_index: int
) -> tuple[int, str, dict[str, Any]]:
    """Aligned with experiments/wallet-trial/trial.py policy()."""
    statement = {
        "type": "AttributeInRange",
        "attributeTag": "monthlyIncome",
        "lower": minimum_monthly_income,
        "upper": INCOME_UPPER_BOUND,
    }
    return registry_index, INCOME_CREDENTIAL_TYPE, statement


def build_residence_statement(buildings: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "AttributeInSet", "attributeTag": "buildingId", "set": list(buildings)}


class CryptoVerifierClient(Protocol):
    def verify(self, presentation: dict[str, Any]) -> dict[str, Any]:
        ...


class VerifierUnavailableError(Exception):
    pass


class CryptoVerificationRejectedError(Exception):
    pass


class BusinessVerificationError(Exception):
    pass


class HttpConcordiumVerifier:
    def __init__(self, endpoint: str, timeout_seconds: float = 20.0) -> None:
        self.endpoint = endpoint
        self.timeout_seconds = timeout_seconds

    def verify(self, presentation: dict[str, Any]) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(self.endpoint, json=presentation)
        except httpx.HTTPError as exc:
            raise VerifierUnavailableError(f"Concordium verifier unreachable: {exc}") from exc
        if resp.status_code >= 500:
            raise VerifierUnavailableError(f"Concordium verifier returned HTTP {resp.status_code}")
        if resp.status_code != 200:
            raise CryptoVerificationRejectedError(f"Concordium verifier rejected proof (HTTP {resp.status_code})")
        try:
            result = resp.json()
        except ValueError as exc:
            raise VerifierUnavailableError("Concordium verifier returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise VerifierUnavailableError("Concordium verifier returned an invalid response")
        return result


@dataclass(frozen=True)
class VerifiedReceipt:
    block_hash: str | None
    registry_index: int
    credential_type: str
    holder_key_hash: str | None = None


def verify_business_layer(
    *,
    verifier_response: dict[str, Any],
    expected_challenge: str,
    expected_registry_index: int,
    expected_credential_type: str,
    expected_statement: dict[str, Any],
    expected_network: str = "testnet",
    expected_registry_subindex: int = 0,
) -> VerifiedReceipt:
    """Layer 2 business assertions extracted and hardened from experiments/wallet-trial/trial.py."""
    rows = verifier_response.get("credentialStatements")
    if (
        verifier_response.get("challenge") != expected_challenge
        or not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
    ):
        raise BusinessVerificationError("挑战值或凭证声明数量不匹配")

    row = rows[0]
    cred_id = row.get("id", "")
    registry = f"{expected_registry_index}:{expected_registry_subindex}"
    pattern = rf"did:ccd:{re.escape(expected_network)}:sci:{registry}/credentialEntry/([0-9a-fA-F]{{64}})"
    match = re.fullmatch(pattern, cred_id) if isinstance(cred_id, str) else None
    if match is None:
        raise BusinessVerificationError("可信签发登记或网络不匹配")

    cred_types = row.get("type", [])
    if not isinstance(cred_types, list) or expected_credential_type not in cred_types:
        raise BusinessVerificationError("凭证类型不匹配")

    if row.get("statement") != [expected_statement]:
        raise BusinessVerificationError("证明条件与后端冻结门槛不匹配")

    block_hash = verifier_response.get("block")
    return VerifiedReceipt(
        block_hash=block_hash if isinstance(block_hash, str) else None,
        registry_index=expected_registry_index,
        credential_type=expected_credential_type,
        holder_key_hash=(
            hashlib.sha256(bytes.fromhex(match[1])).hexdigest()
            if expected_credential_type == RESIDENCE_CREDENTIAL_TYPE else None
        ),
    )
