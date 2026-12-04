"""Encode and sign Concordium Web3 ID commitments without handling wallet randomness."""

import os
from pathlib import Path
import re
from typing import Protocol, TypedDict

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
except ImportError:
    raise ImportError("Commitment signing requires cryptography==49.0.0 with Ed25519 support.") from None


class CommitmentSigner(Protocol):
    @property
    def public_key(self) -> bytes: ...

    def sign(self, message: bytes) -> bytes: ...


class CredentialProof(TypedDict):
    proofPurpose: str
    proofValue: str
    type: str
    verificationMethod: str


class Ed25519CommitmentSigner:
    def __init__(self, seed: bytes) -> None:
        if not isinstance(seed, bytes) or len(seed) != 32:
            raise ValueError("An Ed25519 seed must be 32 bytes.")
        self._key = Ed25519PrivateKey.from_private_bytes(seed)

    @property
    def public_key(self) -> bytes:
        return self._key.public_key().public_bytes_raw()

    def sign(self, message: bytes) -> bytes:
        return self._key.sign(message)


def _u64(value: int) -> bytes:
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError("Expected an unsigned 64-bit integer.")
    return value.to_bytes(8, "big")


def build_signed_message(
    holder_public_key: bytes, registry_index: int, registry_subindex: int, commitments: dict[str, bytes],
) -> bytes:
    """Serialize the preimage in Concordium's SignedCommitments format."""
    if not isinstance(holder_public_key, bytes) or len(holder_public_key) != 32:
        raise ValueError("The holder public key must be 32 bytes.")
    message = bytearray(b"WEB3ID:COMMITMENTS")
    message += holder_public_key + _u64(registry_index) + _u64(registry_subindex) + _u64(len(commitments))
    for tag, point in commitments.items():
        if not isinstance(tag, str) or not isinstance(point, bytes) or len(point) != 48:
            raise ValueError("Each commitment requires a UTF-8 tag and a 48-byte point.")
    for tag in sorted(commitments):
        encoded = tag.encode("utf-8")
        message += _u64(len(encoded)) + encoded + commitments[tag]
    return bytes(message)


def attribute_scalar(value: str) -> bytes:
    encoded = value.encode("utf-8")
    if not 1 <= len(encoded) <= 31:
        raise ValueError("An attribute must occupy 1 to 31 UTF-8 bytes.")
    return bytes([len(encoded)]) + encoded.rjust(31, b"\x00")


def _issuer_did(registry_index: int, registry_subindex: int) -> str:
    return f"did:ccd:testnet:sci:{registry_index}:{registry_subindex}/issuer"


def create_credential_proof(
    signer: CommitmentSigner, holder_public_key: bytes, registry_index: int,
    registry_subindex: int, commitments: dict[str, bytes],
) -> CredentialProof:
    message = build_signed_message(holder_public_key, registry_index, registry_subindex, commitments)
    signature = signer.sign(message)
    if len(signature) != 64:
        raise ValueError("An Ed25519 signature must be 64 bytes.")
    return CredentialProof(
        proofPurpose="assertionMethod", proofValue=signature.hex(), type="Ed25519Signature2020",
        verificationMethod=_issuer_did(registry_index, registry_subindex),
    )


def verify_credential_proof(
    expected_issuer_public_key: bytes, holder_public_key: bytes, registry_index: int,
    registry_subindex: int, commitments: dict[str, bytes], proof: CredentialProof,
) -> bool:
    try:
        if (
            proof["proofPurpose"] != "assertionMethod"
            or proof["type"] != "Ed25519Signature2020"
            or proof["verificationMethod"] != _issuer_did(registry_index, registry_subindex)
            or not re.fullmatch(r"[0-9a-fA-F]{128}", proof["proofValue"])
        ):
            return False
        message = build_signed_message(holder_public_key, registry_index, registry_subindex, commitments)
        Ed25519PublicKey.from_public_bytes(expected_issuer_public_key).verify(bytes.fromhex(proof["proofValue"]), message)
    except (InvalidSignature, KeyError, TypeError, ValueError):
        return False
    return True


def load_signer(
    seed_hex: str | None, seed_file: str | Path | None, expected_public_key: str | None,
) -> Ed25519CommitmentSigner | None:
    """Enable signing only with one seed source and a matching configured issuer key.

    Values come from Settings (see config.Settings); this function takes them as
    arguments so it stays testable without environment access. A seed is never
    logged or stored by this module. Returns None when no seed source is set
    (capability off); raises ValueError on a misconfigured seed or key mismatch.
    """
    if seed_hex is None and seed_file is None:
        return None
    if seed_hex is not None and seed_file is not None:
        raise ValueError("Configure only one commitment signer seed source.")
    if seed_file is not None:
        try:
            seed_hex = Path(seed_file).read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            raise ValueError("The commitment signer seed file could not be read.") from None
    if seed_hex is None or not re.fullmatch(r"[0-9a-fA-F]{64}", seed_hex):
        raise ValueError("The commitment signer seed must be 64 hexadecimal characters.")
    if expected_public_key is None or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_public_key):
        raise ValueError("Configure a 64-character hexadecimal commitment issuer public key.")
    signer = Ed25519CommitmentSigner(bytes.fromhex(seed_hex))
    if signer.public_key != bytes.fromhex(expected_public_key):
        raise ValueError("The commitment signer does not match the configured issuer public key.")
    return signer


def load_signer_from_env() -> Ed25519CommitmentSigner | None:
    """Load the signer from environment variables (kept for tests and tooling).

    The deployed app reads the same values through Settings (config.Settings);
    this wrapper exists so the loader stays directly testable via monkeypatched
    environment variables.
    """
    return load_signer(
        os.environ.get("ZRENT_COMMITMENT_SIGNER_SEED_HEX"),
        os.environ.get("ZRENT_COMMITMENT_SIGNER_SEED_FILE"),
        os.environ.get("ZRENT_COMMITMENT_ISSUER_PUBLIC_KEY"),
    )
