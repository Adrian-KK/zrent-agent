"""Testnet account authentication and authenticated transport to the operator's private issuer."""
import hashlib
import re
import secrets

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.business.service import DomainError
from app.issuer.residence_registration import TESTNET_SUBMISSION_STATUS
from app.issuer.residence_status import _field, _get_field, _protobuf_fields, _query


BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
TESTNET_KEY_ACCOUNTS = "https://wallet-proxy.testnet.concordium.com/v0/keyAccounts/"


def account_bytes(address: str) -> bytes:
    if len(address) != 50 or any(ch not in BASE58 for ch in address):
        raise DomainError(422, "invalid_wallet_account", "Select a valid Concordium testnet account.")
    value = 0
    for ch in address:
        value = value * 58 + BASE58.index(ch)
    data = value.to_bytes((value.bit_length() + 7) // 8, "big")
    if len(data) != 37 or data[0] != 1 or not secrets.compare_digest(
        hashlib.sha256(hashlib.sha256(data[:-4]).digest()).digest()[:4], data[-4:],
    ):
        raise DomainError(422, "invalid_wallet_account", "Select a valid Concordium testnet account.")
    return data[1:33]


def simple_account_key(info: bytes, address: bytes) -> str:
    def single_entry(message, field):
        entries = [v for k, v in _protobuf_fields(message) if k == field]
        if len(entries) != 1:
            raise unsupported
        entry = entries[0]
        # A protobuf map entry may omit the default index (zero).
        if [v for k, v in _protobuf_fields(entry) if k == 1] not in ([], [0]):
            raise unsupported
        return _get_field(entry, 2, bytes)

    unsupported = DomainError(422, "account_unsupported", "Use a single-key Concordium Testnet account.")
    if _get_field(_get_field(info, 10, bytes), 1, bytes) != address:
        raise ValueError("Unexpected account")
    if _get_field(_get_field(info, 5, bytes), 1, int) != 1:
        raise unsupported
    credential = single_entry(info, 4)
    values = [v for k, v in _protobuf_fields(credential) if k in (1, 2)]
    if len(values) != 1:
        raise ValueError("Invalid account credential")
    public_keys = _get_field(values[0], 1, bytes)
    if _get_field(_get_field(public_keys, 2, bytes), 1, int) != 1:
        raise unsupported
    key = _get_field(single_entry(public_keys, 1), 1, bytes)
    if len(key) != 32:
        raise ValueError("Invalid account verification key")
    return key.hex()


class ClaimTransport:
    def __init__(self, settings):
        self.settings = settings

    def account_key(self, wallet: str) -> str:
        address = account_bytes(wallet)
        payload = _field(1, _field(2, b"")) + _field(2, _field(1, _field(1, address)))
        try:
            with httpx.Client() as client:
                info = _query(client, "GetAccountInfo", payload, 8)
            return simple_account_key(info, address)
        except (httpx.HTTPError, ValueError, IndexError, TypeError):
            raise DomainError(503, "wallet_account_lookup_failed", "The site could not read the Testnet account.") from None

    def verify_wallet(self, address: str, challenge: str, account_key: str, signature: dict) -> None:
        invalid = DomainError(403, "wallet_signature_invalid", "The wallet could not authorize this claim.")
        if set(signature) != {"0"} or set(signature["0"]) != {"0"}:
            raise invalid
        raw_sig = signature["0"]["0"]
        if not re.fullmatch(r"[a-fA-F0-9]{128}", raw_sig):
            raise invalid
        digest = hashlib.sha256(account_bytes(address) + bytes(8) + challenge.encode("utf-8")).digest()
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(account_key)).verify(bytes.fromhex(raw_sig), digest)
        except (InvalidSignature, ValueError):
            raise invalid
        try:
            res = httpx.get(TESTNET_KEY_ACCOUNTS + account_key.lower(), params={"onlySimple": "y"}, timeout=8)
            res.raise_for_status()
            rows = res.json()
        except (httpx.HTTPError, ValueError):
            raise DomainError(503, "wallet_verification_unavailable", "Testnet wallet verification is temporarily unavailable.")
        def simple_owner(row):
            if not isinstance(row, dict):
                return False
            key = row.get("public_key")
            return (row.get("address") == address and row.get("is_simple_account") is True
                    and row.get("credential_index") == 0 and row.get("key_index") == 0
                    and isinstance(key, dict) and key.get("schemeId") == "Ed25519"
                    and isinstance(key.get("verifyKey"), str) and key["verifyKey"].lower() == account_key.lower())

        if not isinstance(rows, list) or not any(simple_owner(row) for row in rows):
            raise invalid

    def bridge(self, operation: str, payload: dict | None) -> dict | None:
        base = str(self.settings.zrent_issuer_bridge_url).rstrip("/")
        url = f"{base}/v1/issuances/{operation}"
        token = self.settings.zrent_issuer_bridge_token.get_secret_value()
        try:
            headers = {"Authorization": "Bearer " + token}
            if payload is None:
                result = httpx.get(url, headers=headers, timeout=10, follow_redirects=False)
            else:
                # Allow for the worker lock (3s), startup (25s), request (14s), and cleanup.
                result = httpx.post(url, json=payload, headers=headers,
                                    timeout=httpx.Timeout(45, connect=4), follow_redirects=False)
            if result.status_code == 202 or (payload is None and result.status_code == 404):
                return None
            if result.status_code == 503:
                error = result.json()
                if isinstance(error, dict) and error.get("status") == "not_submitted":
                    return {"status": "not_submitted"}
            if result.status_code == 409:
                raise DomainError(409, "issuance_conflict", "The issuer has a different operation on record.")
            if result.status_code == 422:
                raise DomainError(503, "issuer_policy_mismatch", "The issuer configuration does not match this credential.")
            result.raise_for_status()
            body = result.json()
            if not isinstance(body, dict) or body.get("status") not in ("submitted", "retired"):
                return None
            return body
        except (httpx.HTTPError, ValueError):
            # Reuse this operation ID on recovery. An HTTP failure after submission is ambiguous.
            return None

    def retire(self, operation: str) -> bool:
        base = str(self.settings.zrent_issuer_bridge_url).rstrip("/")
        token = self.settings.zrent_issuer_bridge_token.get_secret_value()
        try:
            result = httpx.post(f"{base}/v1/issuances/{operation}/retire",
                                headers={"Authorization": "Bearer " + token}, timeout=10, follow_redirects=False)
            return result.status_code == 200 and result.json() == {"status": "retired"}
        except (httpx.HTTPError, ValueError):
            return False

    def finality(self, tx: str) -> dict:
        try:
            response = httpx.get(TESTNET_SUBMISSION_STATUS + tx, timeout=8)
            response.raise_for_status()
            result = response.json()
            return result if isinstance(result, dict) else {}
        except (httpx.HTTPError, ValueError):
            return {}
