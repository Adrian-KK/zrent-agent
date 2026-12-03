"""Resolve the configured ZRent Agent Profile against finalized Testnet CIS-8004 state."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
from secrets import compare_digest
from time import monotonic

import httpx

from app.config import Settings
from app.issuer.residence_status import MAX_FINALIZED_HEAD_AGE, TESTNET_GENESIS, _field, _get_field, _query
from app.trust.badge import AgentBadgeGate, AgentProfile, BadgeCheckError


QUERY_SECONDS = 4
MAX_CARD_BYTES = 256 * 1024
CIS_8004_SUPPORT_QUERY = b"\x01\x00\x08CIS-8004"


@dataclass(frozen=True)
class RegistryAgent:
    token_id: bytes
    owner: bytes
    card_url: str | None
    card_hash: bytes | None
    revoked: bool


def decode_agent_view(data: bytes) -> RegistryAgent:
    """Decode CIS-8004 AgentView, including the optional CIS-8 reference."""
    source = BytesIO(data)

    def take(size: int) -> bytes:
        value = source.read(size)
        if len(value) != size:
            raise ValueError("Truncated AgentView")
        return value

    def option() -> bool:
        tag = take(1)
        if tag not in (b"\x00", b"\x01"):
            raise ValueError("Invalid Concordium option")
        return tag == b"\x01"

    def sized_bytes() -> bytes:
        return take(int.from_bytes(take(4), "little"))

    token_id = take(9)
    if token_id[0] != 8:
        raise ValueError("Invalid CIS-2 token length")
    owner = take(32)
    card_url = sized_bytes().decode("utf-8") if option() else None
    card_hash = take(32) if option() else None
    if option():
        take(16)  # CIS-8 contract index and subindex
        if take(1) != b"\x00":
            raise ValueError("Unknown external reference kind")
        sized_bytes()  # namespace
        sized_bytes()  # key_type
        sized_bytes()  # key_bytes
    if option():
        take(32)  # agent wallet
    status = take(1)
    if status not in (b"\x00", b"\x01"):
        raise ValueError("Unknown CIS-8004 agent status")
    take(8)  # registered_at
    revoked_at = take(8) if option() else None
    if option():
        sized_bytes().decode("utf-8")  # revocation reason
    if source.read(1):
        raise ValueError("Unexpected AgentView data")
    return RegistryAgent(token_id, owner, card_url, card_hash, status == b"\x01" or revoked_at is not None)


def _reject(message: str) -> BadgeCheckError:
    return BadgeCheckError(403, "agent_untrusted", message, False)


class RegistryBadgeGate(AgentBadgeGate):
    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None) -> None:
        super().__init__(settings.zrent_agent_badge_mode, settings.zrent_default_agent_profile_id)
        self.settings = settings
        self.transport = transport

    def verify_agent(self, agent_profile_id: str | None = None) -> AgentProfile:
        if self.mode != "active":
            return super().verify_agent(agent_profile_id)
        if agent_profile_id != self.profile_id:
            raise _reject("Agent Profile does not match the trusted conversation binding.")

        cfg = self.settings
        index = cfg.zrent_agent_registry_index
        subindex = cfg.zrent_agent_registry_subindex
        token_id = cfg.zrent_agent_registry_token_id
        contract_name = cfg.zrent_agent_registry_contract_name
        operator = cfg.zrent_agent_operator_account_hex
        card_url = cfg.zrent_agent_card_url
        if (
            cfg.zrent_concordium_network != "testnet"
            or index is None or token_id is None or not contract_name or not operator or not card_url
        ):
            raise BadgeCheckError(503, "registry_unconfigured", "Testnet Agent Registry profile is not configured.", False)
        try:
            url = httpx.URL(card_url)
        except httpx.InvalidURL:
            raise BadgeCheckError(503, "registry_unconfigured", "The Agent Card URL is invalid.", False) from None
        if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
            raise BadgeCheckError(503, "registry_unconfigured", "The Agent Card must have a pinned HTTPS URL.", False)

        token = b"\x08" + token_id.to_bytes(8, "little")
        deadline = monotonic() + QUERY_SECONDS

        def remaining() -> float:
            timeout = deadline - monotonic()
            if timeout <= 0:
                raise TimeoutError("Agent Registry check timed out")
            return timeout

        try:
            with httpx.Client(transport=self.transport, follow_redirects=False) as client:
                consensus = _query(client, "GetConsensusInfo", b"", remaining())
                genesis = _get_field(_get_field(consensus, 2, bytes), 1, bytes)
                block = _get_field(consensus, 6, bytes)
                finalized_ms = _get_field(_get_field(consensus, 24, bytes), 1, int)
                now = datetime.now(timezone.utc)
                finalized = datetime.fromtimestamp(finalized_ms / 1000, timezone.utc)
                if (genesis != TESTNET_GENESIS or len(_get_field(block, 1, bytes)) != 32
                        or not now - MAX_FINALIZED_HEAD_AGE <= finalized <= now + timedelta(seconds=QUERY_SECONDS)):
                    raise ValueError("Invalid or stale Testnet finalized head")

                def invoke(method: str, parameter: bytes) -> bytes:
                    response = _query(client, "InvokeInstance", b"".join((
                        _field(1, _field(3, block)),
                        _field(3, _field(1, index) + _field(2, subindex)),
                        _field(4, b""),
                        _field(5, _field(1, f"{contract_name}.{method}".encode("ascii"))),
                        _field(6, _field(1, parameter)),
                        _field(7, _field(1, 100_000)),
                    )), remaining())
                    return _get_field(_get_field(response, 1, bytes), 1, bytes)

                if invoke("supports", CIS_8004_SUPPORT_QUERY) != b"\x01\x00\x01":
                    raise _reject("The configured Agent Registry does not support CIS-8004.")
                record = decode_agent_view(invoke("agentOf", token))
                if record.revoked:
                    raise _reject("Agent Badge has been revoked.")
                if record.token_id != token or record.owner != bytes.fromhex(operator):
                    raise _reject("The registry identity does not match the configured agent.")
                if record.card_url != card_url or record.card_hash is None:
                    raise _reject("The Agent Card URL or on-chain digest does not match the configured profile.")

                # Fetch only the operator-pinned URL. Redirects and response bodies never reach the model.
                content = bytearray()
                with client.stream("GET", url, timeout=remaining()) as response:
                    response.raise_for_status()
                    for chunk in response.iter_bytes():
                        remaining()
                        if len(content) + len(chunk) > MAX_CARD_BYTES:
                            raise _reject("Agent Card exceeds the supported size.")
                        content.extend(chunk)
                digest = sha256(content).digest()
                if not compare_digest(digest, record.card_hash):
                    raise _reject("Agent Card digest does not match the on-chain digest.")
                if not isinstance(json.loads(content), dict):
                    raise _reject("Agent Card must be a JSON object.")
                remaining()
        except (httpx.HTTPError, IndexError, ValueError, OverflowError, OSError, RecursionError):
            raise BadgeCheckError(503, "registry_unavailable", "Agent Registry verification is temporarily unavailable.", True) from None

        return AgentProfile(
            agent_profile_id=self.profile_id,
            operator=record.owner.hex(),
            registry_id=f"concordium:testnet:cis-8004:{index}:{subindex}:{token_id}",
            agent_card_hash=f"sha256:{digest.hex()}",
            badge_status="active",
            service_auth_ref="ZRENT_SERVICE_TOKEN",
        )
