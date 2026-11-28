"""Two-layer ZK verification: Concordium testnet verifier + ZRent business assertions."""
import re
from dataclasses import dataclass
from typing import Any, Protocol
import httpx


INCOME_REGISTRY_INDEX = 13117
RESIDENCE_REGISTRY_INDEX = 13130
INCOME_CREDENTIAL_TYPE = "SimulatedMonthlyIncome"
INCOME_UPPER_BOUND = 1_000_000


def build_income_policy(minimum_monthly_income: int) -> tuple[int, str, dict[str, Any]]:
    """Aligned with experiments/wallet-trial/trial.py policy()."""
    statement = {
        "type": "AttributeInRange",
        "attributeTag": "monthlyIncome",
        "lower": minimum_monthly_income,
        "upper": INCOME_UPPER_BOUND,
    }
    return INCOME_REGISTRY_INDEX, INCOME_CREDENTIAL_TYPE, statement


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
        return resp.json()


@dataclass(frozen=True)
class VerifiedReceipt:
    block_hash: str | None
    registry_index: int
    credential_type: str


def verify_business_layer(
    *,
    verifier_response: dict[str, Any],
    expected_challenge: str,
    expected_registry_index: int,
    expected_credential_type: str,
    expected_statement: dict[str, Any],
    expected_network: str = "testnet",
) -> VerifiedReceipt:
    """Layer 2 business assertions extracted and hardened from experiments/wallet-trial/trial.py."""
    rows = verifier_response.get("credentialStatements", [])
    if verifier_response.get("challenge") != expected_challenge or len(rows) != 1:
        raise BusinessVerificationError("挑战值或凭证声明数量不匹配")

    row = rows[0]
    cred_id = row.get("id", "")
    pattern = rf"did:ccd:{re.escape(expected_network)}:sci:{expected_registry_index}:0/credentialEntry/[0-9a-fA-F]{{64}}"
    if not re.fullmatch(pattern, cred_id):
        raise BusinessVerificationError("可信签发登记或网络不匹配")

    cred_types = row.get("type", [])
    if expected_credential_type not in cred_types:
        raise BusinessVerificationError("凭证类型不匹配")

    if row.get("statement") != [expected_statement]:
        raise BusinessVerificationError("证明条件与后端冻结门槛不匹配")

    return VerifiedReceipt(
        block_hash=verifier_response.get("block"),
        registry_index=expected_registry_index,
        credential_type=expected_credential_type,
    )
