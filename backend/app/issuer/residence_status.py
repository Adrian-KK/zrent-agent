"""Current Residence state from the official Testnet node's read-only CIS-4 view."""

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
from time import monotonic
from typing import Literal

import httpx

from app.config import Settings
from app.issuer.residence_registration import TESTNET_SUBMISSION_STATUS, TRANSACTION_HASH, finalized_registration


Status = Literal["active", "revoked", "expired", "unknown"]
FRESH_SECONDS = 5
LOOKUP_TIMEOUT_SECONDS = 15
TESTNET_QUERIES = "https://grpc.testnet.concordium.com:20000/concordium.v2.Queries/"
TESTNET_GENESIS = bytes.fromhex("4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796")
MAX_FINALIZED_HEAD_AGE = timedelta(minutes=1)
_restricted_request = ContextVar("residence_status_http_request", default=False)

# HTTPX logs complete request URLs, including the transaction lookup reference.
logging.getLogger("httpx").addFilter(lambda _: not _restricted_request.get())


@dataclass(frozen=True)
class ResidenceIssue:
    issue_id: str
    occupancy_id: str
    occupancy_version: int
    registry_index: int
    registry_subindex: int
    valid_until: datetime
    status: str
    revoked_at: str | None
    transaction_hash: str = field(repr=False)
    holder_key_hash: str = field(repr=False)
    registration_verified: bool = False


@dataclass(frozen=True)
class ResidenceStatus:
    status: Status
    queried_at: datetime
    source: Literal["local", "chain"]
    started_at: float = field(default_factory=monotonic, repr=False)

    def is_current(self) -> bool:
        return self.source == "chain" and 0 <= monotonic() - self.started_at <= FRESH_SECONDS

    def permits_use(self) -> bool:
        return self.status == "active" and self.is_current()

    def unavailable(self) -> bool:
        return self.status == "unknown" or (self.source == "chain" and not self.is_current())


def _varint(value: int) -> bytes:
    encoded = bytearray()
    while value >= 128:
        encoded.append((value & 127) | 128)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Invalid protobuf varint")


def _field(number: int, value: bytes | int) -> bytes:
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _protobuf_fields(data: bytes):
    offset = 0
    while offset < len(data):
        key, offset = _read_varint(data, offset)
        wire_type = key & 7
        if wire_type == 0:
            value, offset = _read_varint(data, offset)
        else:
            if wire_type == 2:
                size, offset = _read_varint(data, offset)
            elif wire_type in (1, 5):
                size = 8 if wire_type == 1 else 4
            else:
                raise ValueError("Unsupported protobuf wire type")
            value = data[offset:offset + size]
            offset += size
            if offset > len(data):
                raise ValueError("Truncated protobuf field")
        yield key >> 3, value


def _get_field(data: bytes, number: int, expected_type: type):
    values = [value for key, value in _protobuf_fields(data) if key == number]
    if len(values) != 1 or not isinstance(values[0], expected_type):
        raise ValueError("Invalid Concordium response field")
    return values[0]


def _frames(data: bytes):
    offset = 0
    while offset < len(data):
        flag = data[offset]
        length = int.from_bytes(data[offset + 1:offset + 5], "big")
        start = offset + 5
        offset = start + length
        if offset > len(data):
            raise ValueError("Truncated gRPC-Web frame")
        yield flag, data[start:offset]


def _query(client: httpx.Client, method: str, payload: bytes, timeout: float) -> bytes:
    response = client.post(
        TESTNET_QUERIES + method, content=b"\0" + len(payload).to_bytes(4, "big") + payload,
        headers={"content-type": "application/grpc-web+proto", "x-grpc-web": "1",
                 "grpc-timeout": f"{int(timeout * 1000)}m"}, timeout=timeout,
    )
    response.raise_for_status()
    if response.headers.get("content-type", "").split(";")[0] != "application/grpc-web+proto":
        raise ValueError("Invalid gRPC-Web content type")
    frames = list(_frames(response.content))
    if (
        [flag for flag, _ in frames] != [0, 128]
        or response.headers.get("grpc-status", "0") != "0"
        or [line for line in frames[1][1].lower().splitlines() if line.startswith(b"grpc-status:")]
        not in ([b"grpc-status:0"], [b"grpc-status: 0"])
    ):
        raise ValueError("Concordium query failed")
    return frames[0][1]


class ResidenceStatusReader:
    def __init__(
        self, settings: Settings, *, transport: httpx.BaseTransport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.settings = settings
        self.transport = transport
        self.clock = clock

    def read(self, issue: ResidenceIssue, *, now: datetime) -> ResidenceStatus:
        started = monotonic()
        deadline = started + LOOKUP_TIMEOUT_SECONDS

        def remaining() -> float:
            seconds = deadline - monotonic()
            if seconds <= 0:
                raise TimeoutError("Residence status query timed out")
            return seconds

        if issue.revoked_at is not None or issue.status == "revoked":
            return ResidenceStatus("revoked", self.clock(), "local", started)
        if now >= issue.valid_until:
            return ResidenceStatus("expired", self.clock(), "local", started)
        if (
            issue.status != "issued" or self.settings.zrent_concordium_network != "testnet"
            or issue.registry_index != self.settings.zrent_residence_registry_index
            or issue.registry_subindex != self.settings.zrent_residence_registry_subindex
            or not TRANSACTION_HASH.fullmatch(issue.transaction_hash)
        ):
            return ResidenceStatus("unknown", self.clock(), "local", started)

        token = _restricted_request.set(True)
        try:
            with httpx.Client(transport=self.transport) as client:
                tx = client.get(TESTNET_SUBMISSION_STATUS + issue.transaction_hash, timeout=remaining())
                tx.raise_for_status()
                registration = finalized_registration(
                    tx.json(), issue.transaction_hash, issue.registry_index, issue.registry_subindex, issue.holder_key_hash,
                )
                if registration is None or registration[1] < issue.valid_until:
                    raise ValueError("Invalid Residence registration")
                holder_key = registration[0]

                # Official gRPC v2 schema. Pin InvokeInstance to the exact hash just
                # obtained from GetConsensusInfo, never the best (unfinalized) block.
                consensus = _query(client, "GetConsensusInfo", b"", remaining())
                # Historical registration and connection setup do not date the view.
                # Once the finalized head is observed, its live result has only five seconds.
                head_observed = monotonic()
                deadline = min(deadline, head_observed + FRESH_SECONDS)
                genesis = _get_field(_get_field(consensus, 2, bytes), 1, bytes)
                block = _get_field(consensus, 6, bytes)
                finalized_ms = _get_field(_get_field(consensus, 24, bytes), 1, int)
                finalized = datetime.fromtimestamp(finalized_ms / 1000, timezone.utc)
                if (
                    genesis != TESTNET_GENESIS or len(_get_field(block, 1, bytes)) != 32
                    or self.clock() - finalized > MAX_FINALIZED_HEAD_AGE
                    or finalized - self.clock() > timedelta(seconds=FRESH_SECONDS)
                ):
                    raise ValueError("Invalid or stale Concordium finalized head")
                response = _query(client, "InvokeInstance", b"".join((
                    _field(1, _field(3, block)),
                    _field(3, _field(1, issue.registry_index) + _field(2, issue.registry_subindex)),
                    _field(4, b""),
                    _field(5, _field(1, b"credential_registry.credentialStatus")),
                    _field(6, _field(1, holder_key)),
                    _field(7, _field(1, 100_000)),
                )), remaining())
                result = _get_field(_get_field(response, 1, bytes), 1, bytes)
                remaining()
                queried_at = self.clock()
                if queried_at - finalized > MAX_FINALIZED_HEAD_AGE:
                    raise ValueError("Concordium finalized head became stale during the view")
                if max(now, queried_at) >= issue.valid_until:
                    return ResidenceStatus("expired", queried_at, "local", started)
                # SDK 12.1 CIS4.CredentialStatus: Active=0, Revoked=1, Expired=2,
                # NotActivated=3. Only the exact one-byte Active result is eligible.
                status: Status = {b"\x00": "active", b"\x01": "revoked", b"\x02": "expired"}.get(result, "unknown")
                return ResidenceStatus(status, queried_at, "chain", head_observed)
        except (httpx.HTTPError, AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
            return ResidenceStatus("unknown", self.clock(), "chain", started)
        finally:
            _restricted_request.reset(token)
