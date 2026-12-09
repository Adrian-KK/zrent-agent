"""Read a finalized Residence registration without retaining the holder public key."""

from datetime import datetime, timezone
import hashlib
import re
from typing import Any


TESTNET_SUBMISSION_STATUS = "https://wallet-proxy.testnet.concordium.com/v0/submissionStatus/"
TRANSACTION_HASH = re.compile(r"[0-9a-f]{64}")


def _is_credential_registration(event: str, holder_key: bytes, credential_type: str) -> bool:
    data = bytes.fromhex(event)
    if not data.startswith(b"\xf9" + holder_key) or len(data) < 36:
        return False
    hash_flag_offset = 35 + int.from_bytes(data[33:35], "little")
    if hash_flag_offset >= len(data) or data[hash_flag_offset] not in (0, 1):
        return False
    type_offset = hash_flag_offset + 1 + 32 * data[hash_flag_offset]
    expected = credential_type.encode("ascii")
    return data[type_offset : type_offset + 1 + len(expected)] == bytes([len(expected)]) + expected


def finalized_registration(
    result: dict[str, Any], transaction_hash: str, registry_index: int, registry_subindex: int,
    holder_key_hash: str, credential_type: str = "Residence",
) -> tuple[bytes, datetime] | None:
    if (result.get("status"), result.get("outcome"), result.get("transactionHash")) != (
        "finalized", "success", transaction_hash,
    ):
        return None
    registration = None
    for update in result.get("trace", []):
        if (
            update.get("type") != "updated"
            or update.get("receiveName") != "credential_registry.registerCredential"
            or update.get("address") != {"index": registry_index, "subindex": registry_subindex}
        ):
            continue
        argument = bytes.fromhex(update["message"])
        # CIS-4 registration starts with the 32-byte Ed25519 credential holder key,
        # then revocable, validFrom, and an optional validUntil. The SDK puts the
        # same key in the Web3 ID DID's credentialEntry suffix and reports it as
        # credentialEntry(...).credentialInfo.holderPubKey. It is not a wallet account.
        if len(argument) < 50 or argument[41] != 1:
            continue
        holder_key = argument[:32]
        if hashlib.sha256(holder_key).hexdigest() != holder_key_hash:
            continue
        if any(_is_credential_registration(event, holder_key, credential_type) for event in update["events"]):
            if registration is not None:
                return None
            expiry_ms = int.from_bytes(argument[42:50], "little")
            registration = (holder_key, datetime.fromtimestamp(expiry_ms / 1000, timezone.utc))
    return registration
