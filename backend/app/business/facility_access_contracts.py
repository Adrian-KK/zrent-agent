"""Restricted wire models for the browser and terminal access ceremonies."""

from typing import Annotated, Literal

from pydantic import AfterValidator, JsonValue, StringConstraints
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

from app.business.contracts import FacilityReference, StrictModel
from app.business.facility_contracts import Version


def canonical_base64url(value: str) -> str:
    if bytes_to_base64url(base64url_to_bytes(value)) != value:
        raise ValueError("Invalid base64url")
    return value


EncodedBytes = Annotated[str, StringConstraints(min_length=1, max_length=32768, pattern=r"^[A-Za-z0-9_-]+$"),
                         AfterValidator(canonical_base64url)]
Nonce = Annotated[str, StringConstraints(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$"),
                  AfterValidator(canonical_base64url)]


class EmptyAccessBody(StrictModel):
    pass


class CredentialResponse(StrictModel):
    clientDataJSON: EncodedBytes


class RegistrationResponse(CredentialResponse):
    attestationObject: EncodedBytes
    transports: list[Literal["usb", "nfc", "ble", "internal", "hybrid", "smart-card"]] | None = None
    authenticatorData: EncodedBytes | None = None
    publicKey: EncodedBytes | None = None
    publicKeyAlgorithm: int | None = None


class AssertionResponse(CredentialResponse):
    authenticatorData: EncodedBytes
    signature: EncodedBytes
    userHandle: EncodedBytes | None = None


class WebAuthnCredential(StrictModel):
    id: EncodedBytes
    rawId: EncodedBytes
    type: Literal["public-key"]
    authenticatorAttachment: Literal["platform", "cross-platform"] | None = None
    clientExtensionResults: dict[str, JsonValue] | None = None


class RegistrationCredential(WebAuthnCredential):
    response: RegistrationResponse


class AssertionCredential(WebAuthnCredential):
    response: AssertionResponse


class PasskeyRegisterBody(StrictModel):
    registrationId: FacilityReference
    credential: RegistrationCredential


class EntryOptionsBody(StrictModel):
    terminalChallengeId: FacilityReference
    nonce: Nonce
    expectedVersion: Version


class EntryBody(StrictModel):
    entryChallengeId: FacilityReference
    assertion: AssertionCredential
