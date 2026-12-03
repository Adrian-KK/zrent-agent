"""Trusted deployment inputs for the WebAuthn RP, key ring and terminal identities."""

import json
import re
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from urllib.parse import urlsplit

from typing import Annotated

from pydantic import Field, StringConstraints

from app.business.contracts import FacilityId, StrictModel
from app.business.facility_contracts import Version
from app.config import Settings
from app.db.database import Database


class TerminalConfiguration(StrictModel):
    facilityId: FacilityId
    enabled: Annotated[bool, Field(strict=True)]
    version: Version
    tokenSha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


@dataclass(frozen=True)
class TerminalCaller:
    terminal_id: str
    facility_id: str
    version: int

    @property
    def principal(self) -> str:
        return f"terminal:{self.terminal_id}"


@dataclass(frozen=True, repr=False)
class AccessDeployment:
    rp_id: str
    origin: str
    gateway_token: bytes
    key_version: str
    keys: dict[str, bytes] = field(repr=False)
    terminals: dict[str, TerminalConfiguration] = field(repr=False)

    @classmethod
    def load(cls, cfg: Settings) -> "AccessDeployment | None":
        if not (cfg.zrent_enable_facilities and cfg.zrent_enable_site_access and cfg.zrent_access_rp_id):
            return None
        try:
            rp_id = cfg.zrent_access_rp_id
            origin = cfg.zrent_access_origin or ""
            parsed = urlsplit(origin)
            host = parsed.hostname or ""
            if (
                not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", rp_id)
                or parsed.scheme != "https" or origin != f"https://{host}" + (f":{parsed.port}" if parsed.port else "")
                or parsed.port == 443 or not (host == rp_id or host.endswith("." + rp_id))
            ):
                raise ValueError
            gateway = cfg.zrent_access_gateway_token.get_secret_value().encode()
            key_version = cfg.zrent_access_key_version
            key_data = json.loads(cfg.zrent_access_keys.get_secret_value())
            keys = {}
            for version, secret in key_data.items():
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", version) or not re.fullmatch(r"[a-fA-F0-9]{64}", secret):
                    raise ValueError
                keys[version] = bytes.fromhex(secret)
            if key_version not in keys or len(gateway) < 32:
                raise ValueError
            raw_terminals = json.loads(cfg.zrent_access_terminals.get_secret_value()) if cfg.zrent_access_terminals else {}
            terminals = {}
            token_digests = {sha256(gateway).hexdigest()}
            for terminal_id, value in raw_terminals.items():
                terminal = TerminalConfiguration.model_validate(value)
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", terminal_id) or terminal.tokenSha256 in token_digests:
                    raise ValueError
                token_digests.add(terminal.tokenSha256)
                terminals[terminal_id] = terminal
        except (AttributeError, TypeError, ValueError):
            raise ValueError("Invalid facility access deployment configuration.") from None
        return cls(rp_id, origin, gateway, key_version, keys, terminals)

    def install_terminals(self, db: Database) -> None:
        with db.write_transaction() as conn:
            for terminal_id, terminal in self.terminals.items():
                old = conn.execute(
                    "SELECT facility_id, enabled, version FROM facility_access_terminals WHERE terminal_id = ?",
                    (terminal_id,),
                ).fetchone()
                values = (terminal.facilityId.value, terminal.enabled, terminal.version)
                if old is not None and (
                    old["version"] > terminal.version or (old["version"] == terminal.version and tuple(old) != values)
                ):
                    raise ValueError("Facility terminal changes require a newer version.")
                conn.execute("""
                    INSERT INTO facility_access_terminals (terminal_id, facility_id, enabled, version) VALUES (?, ?, ?, ?)
                    ON CONFLICT (terminal_id) DO UPDATE SET facility_id = excluded.facility_id,
                        enabled = excluded.enabled, version = excluded.version
                """, (terminal_id, *values))

    def authenticate_terminal(self, token: str) -> TerminalCaller | None:
        if not 32 <= len(token) <= 256:
            return None
        digest = sha256(token.encode()).hexdigest()
        caller = None
        for terminal_id, terminal in self.terminals.items():
            if compare_digest(digest, terminal.tokenSha256):
                caller = TerminalCaller(terminal_id, terminal.facilityId.value, terminal.version)
        return caller
