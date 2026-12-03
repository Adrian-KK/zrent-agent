"""Offline tests of the bound agent's Testnet registry and hosted Agent Card."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.issuer.residence_status import TESTNET_GENESIS, _field, _get_field
from app.main import create_app
from app.trust.registry import RegistryBadgeGate


CARD = b'{ "name": "Offline ZRent test fixture" }\n'
CARD_URL = "https://card.example.invalid/.well-known/agent-card.json"
OWNER = b"\xab" * 32
TOKEN = b"\x08" + (7).to_bytes(8, "little")
BLOCK = _field(1, b"\x42" * 32)
RENTER = {"X-ZRent-User-Id": "bound-renter"}


def frame(payload, flag=0):
    return bytes([flag]) + len(payload).to_bytes(4, "big") + payload


class RegistryTransport:
    def __init__(self, case):
        self.case = case
        self.calls = []

    def __call__(self, request):
        if request.method == "GET":
            assert str(request.url) == CARD_URL
            assert "X-ZRent-Service-Token" not in request.headers
            self.calls.append("card")
            if self.case == "redirect":
                return httpx.Response(302, headers={"Location": "https://unexpected.example.invalid"})
            card = CARD.strip() if self.case == "card_changed" else CARD
            return httpx.Response(200, content=card)

        assert request.url.host == "grpc.testnet.concordium.com"
        if request.url.path.endswith("/GetConsensusInfo"):
            self.calls.append("consensus")
            if self.case == "timeout":
                raise httpx.ReadTimeout("private test transport detail")
            head_time = datetime.now(timezone.utc)
            if self.case == "stale":
                head_time -= timedelta(minutes=5)
            genesis = b"\x33" * 32 if self.case == "wrong_network" else TESTNET_GENESIS
            payload = _field(2, _field(1, genesis)) + _field(6, BLOCK)
            payload += _field(24, _field(1, int(head_time.timestamp() * 1000)))
        else:
            assert request.url.path.endswith("/InvokeInstance")
            invoke = request.content[5:]
            assert _get_field(invoke, 1, bytes) == _field(3, BLOCK)
            assert _get_field(invoke, 3, bytes) == _field(1, 42) + _field(2, 9)
            method = _get_field(_get_field(invoke, 5, bytes), 1, bytes)
            parameter = _get_field(_get_field(invoke, 6, bytes), 1, bytes)
            if method == b"offline_registry.supports":
                self.calls.append("supports")
                assert parameter == b"\x01\x00\x08CIS-8004"
                result = b"\x01\x00\x00" if self.case == "wrong_contract" else b"\x01\x00\x01"
            else:
                assert method == b"offline_registry.agentOf" and parameter == TOKEN
                self.calls.append("agentOf")
                owner = b"\xce" * 32 if self.case == "wrong_owner" else OWNER
                url = (CARD_URL + "/unexpected" if self.case == "wrong_url" else CARD_URL).encode()
                digest = sha256(CARD).digest()
                status = b"\x01" if self.case == "revoked" else b"\x00"
                result = (TOKEN + owner + b"\x01" + len(url).to_bytes(4, "little") + url + b"\x01" + digest
                          + b"\x00\x00" + status + bytes(8) + b"\x00\x00")
                if self.case == "malformed":
                    result = result[:-1]
            payload = _field(1, _field(1, result))
        return httpx.Response(
            200, headers={"content-type": "application/grpc-web+proto"},
            content=frame(payload) + frame(b"grpc-status: 0\r\n", 128),
        )


def create_draft(client, settings, session):
    return client.post(
        "/api/requests",
        headers={
            "X-ZRent-Service-Token": settings.zrent_service_token,
            "X-ZRent-Runtime-Session-Id": session,
            "X-ZRent-User-Id": "untrusted-header",
            "Idempotency-Key": "offline-agent-draft",
        },
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    )


def bind(client):
    conversation = client.post("/api/conversations", headers=RENTER, json={})
    assert conversation.status_code == 201
    return conversation.json()


@pytest.mark.parametrize(("case", "status", "code", "card_requested"), [
    ("active", 201, None, True),
    ("card_changed", 403, "agent_untrusted", True),
    ("revoked", 403, "agent_untrusted", False),
    ("wrong_owner", 403, "agent_untrusted", False),
    ("wrong_url", 403, "agent_untrusted", False),
    ("wrong_contract", 403, "agent_untrusted", False),
    ("wrong_network", 503, "registry_unavailable", False),
    ("stale", 503, "registry_unavailable", False),
    ("malformed", 503, "registry_unavailable", False),
    ("timeout", 503, "registry_unavailable", False),
    ("redirect", 503, "registry_unavailable", True),
    ("wrong_profile", 403, "agent_untrusted", False),
])
def test_agent_registry_gates_bound_draft(tmp_path, case, status, code, card_requested):
    settings = Settings(
        _env_file=None, zrent_db_path=str(tmp_path / "agent.sqlite"),
        zrent_default_agent_profile_id="offline-agent-profile",
        zrent_agent_registry_index=42, zrent_agent_registry_subindex=9, zrent_agent_registry_token_id=7,
        zrent_agent_registry_contract_name="offline_registry",
        zrent_agent_operator_account_hex=OWNER.hex(), zrent_agent_card_url=CARD_URL,
    )
    handler = RegistryTransport(case)
    gate = RegistryBadgeGate(settings, transport=httpx.MockTransport(handler))
    app = create_app(settings=settings, badge_gate=gate)
    with TestClient(app) as client:
        binding = bind(client)
        if case == "wrong_profile":
            with app.state.zrent_service.db.write_transaction() as conn:
                conn.execute("UPDATE conversations SET agent_profile_id = 'old-agent-profile'")
        response = create_draft(client, settings, binding["runtimeSessionId"])
        assert response.status_code == status, response.text
        assert ("card" in handler.calls) == card_requested
        if code:
            assert response.json()["error"]["code"] == code
            assert response.json()["error"]["retryable"] == (code == "registry_unavailable")
            assert "private test transport detail" not in response.text
            with app.state.zrent_service.db.read() as conn:
                assert conn.execute("SELECT count(*) FROM requests").fetchone()[0] == 0
        else:
            assert handler.calls == ["consensus", "supports", "agentOf", "card"]
            profile = gate.verify_agent(binding["agentProfileId"])
            assert profile.agent_profile_id == "offline-agent-profile"
            assert profile.operator == OWNER.hex()
            assert profile.registry_id == "concordium:testnet:cis-8004:42:9:7"
            assert profile.agent_card_hash == f"sha256:{sha256(CARD).hexdigest()}"
            assert profile.badge_status == "active" and profile.service_auth_ref == "ZRENT_SERVICE_TOKEN"
            request_id = response.json()["requestId"]
            assert client.get(f"/api/requests/{request_id}", headers=RENTER).status_code == 200
            assert client.get(f"/api/requests/{request_id}",
                              headers={"X-ZRent-User-Id": "untrusted-header"}).status_code == 404


def test_default_backend_uses_simple_badge_gate_without_registry(tmp_path):
    """No registry configured -> fall back to the simple badge gate (demo).

    The Registry gate is only used once ZRENT_AGENT_REGISTRY_INDEX is set.
    Without a live CIS-8004 registry the backend still enforces a mandatory
    Badge check (simple gate, mode from ZRENT_AGENT_BADGE_MODE, default
    "active"), so agent drafts are accepted instead of 503
    registry_unconfigured. The Registry gate itself is covered by the
    parametrized cases above when a registry IS configured.
    """
    settings = Settings(_env_file=None, zrent_db_path=str(tmp_path / "fallback.sqlite"),
                        zrent_agent_registry_index=None)
    with TestClient(create_app(settings=settings)) as client:
        binding = bind(client)
        response = create_draft(client, settings, binding["runtimeSessionId"])
        assert response.status_code == 201
        renter_draft = client.post(
            "/api/requests", headers={**RENTER, "Idempotency-Key": "direct-renter-draft"},
            json={"action": "income_precheck", "target": {"roomId": "B02"}},
        )
        assert renter_draft.status_code == 201
