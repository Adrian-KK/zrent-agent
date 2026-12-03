"""Backend-enforced Concordium Agent Badge verification gate."""
from dataclasses import dataclass
from typing import Literal


BadgeStatus = Literal["active", "revoked", "card_hash_mismatch", "registry_unavailable"]


@dataclass(frozen=True)
class AgentProfile:
    agent_profile_id: str
    operator: str
    registry_id: str
    agent_card_hash: str
    badge_status: BadgeStatus
    service_auth_ref: str | None = None


class BadgeCheckError(Exception):
    def __init__(self, status_code: int, code: str, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable


class AgentBadgeGate:
    """Mandatory backend check — never exposed as an optional model tool."""

    def __init__(self, mode: BadgeStatus = "active", profile_id: str = "zrent-agent-v1") -> None:
        self.mode: BadgeStatus = mode
        self.profile_id = profile_id

    def verify_agent(self, agent_profile_id: str | None = None) -> AgentProfile:
        pid = agent_profile_id or self.profile_id
        if self.mode == "revoked":
            raise BadgeCheckError(
                status_code=403,
                code="agent_untrusted",
                message="Agent Badge 已被撤销，后端已拒绝受理。",
                retryable=False,
            )
        if self.mode == "card_hash_mismatch":
            raise BadgeCheckError(
                status_code=403,
                code="agent_untrusted",
                message="Agent Card 摘要校验不匹配，后端已拒绝受理。",
                retryable=False,
            )
        if self.mode == "registry_unavailable":
            raise BadgeCheckError(
                status_code=503,
                code="registry_unavailable",
                message="Agent Registry 服务暂不可用，请稍后重试。",
                retryable=True,
            )
        return AgentProfile(
            agent_profile_id=pid,
            operator="zrent-platform",
            registry_id="concordium:testnet:zrent-agent-s1",
            agent_card_hash="sha256:s1-placeholder-replace-with-live-registry-hash",
            badge_status="active",
        )
