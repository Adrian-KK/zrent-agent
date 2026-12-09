import hashlib
import json
import secrets
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.business.service import DomainError, PropertyCaller
from app.business.facility_time import utc_text
from app.config import Settings
from app.issuer import residence_status
from app.issuer.residence_status import (
    ResidenceIssue, ResidenceStatus, ResidenceStatusReader, TESTNET_GENESIS, _field, _get_field,
)
from app.zk.verifier import build_residence_statement, verify_business_layer
from test_facilities_d2 import NOW, error
from test_facilities_d3 import consent, env, make_draft, proof_request, seed_other, submit, wallet
from test_facilities_d4 import all_rows, booking, details, make_booking
from test_parking_reviews import HOLDER_KEY, OTHER, REGISTRY, RENTER, SUBINDEX


TX = hashlib.sha256(b"a").hexdigest()
HOLDER = bytes.fromhex(HOLDER_KEY)
EXPIRY = NOW + timedelta(days=20)
BLOCK = b"\x13" * 32


def _frame(flag, payload):
    return bytes([flag]) + len(payload).to_bytes(4, "big") + payload


class Node:
    def __init__(self):
        self.calls = []
        self.status = b"\x00"
        self.epoch = NOW
        self.network = TESTNET_GENESIS
        self.registration_holder = HOLDER
        self.fail = False

    def __call__(self, req):
        name = req.url.path.rsplit("/", 1)[-1]
        self.calls.append(name)
        if name == TX:
            holder = self.registration_holder
            args = holder + b"\x01" + bytes(8) + b"\x01" + int(EXPIRY.timestamp() * 1000).to_bytes(8, "little")
            event = b"\xf9" + holder + b"\x00\x00\x00\x09Residence"
            return httpx.Response(200, json={
                "status": "finalized", "outcome": "success", "transactionHash": TX,
                "trace": [{"type": "updated", "receiveName": "credential_registry.registerCredential",
                           "address": {"index": REGISTRY, "subindex": SUBINDEX}, "message": args.hex(),
                           "events": [event.hex()]}],
            })
        if name == "GetConsensusInfo":
            assert req.content == bytes(5)
            payload = (
                _field(2, _field(1, self.network)) + _field(6, _field(1, BLOCK))
                + _field(24, _field(1, int(self.epoch.timestamp() * 1000)))
            )
        else:
            assert name == "InvokeInstance"
            argument = req.content[5:]
            assert _get_field(argument, 1, bytes) == b"\x1a\x22\x0a\x20" + BLOCK
            assert _get_field(_get_field(argument, 3, bytes), 1, int) == REGISTRY
            assert _get_field(_get_field(argument, 3, bytes), 2, int) == SUBINDEX
            assert _get_field(_get_field(argument, 5, bytes), 1, bytes) == b"credential_registry.credentialStatus"
            assert _get_field(argument, 6, bytes) == b"\x0a\x20" + HOLDER
            if self.fail:
                raise httpx.ReadTimeout("fixture unavailable", request=req)
            payload = _field(1, _field(1, self.status))
        return httpx.Response(200, headers={"content-type": "application/grpc-web+proto"},
                              content=_frame(0, payload) + _frame(128, b"grpc-status: 0\r\n"))


@pytest.fixture
def house(env):
    token = secrets.token_urlsafe(32)
    env.settings.zrent_property_service_token = SecretStr(token)
    headers = {"X-ZRent-Property-Token": token}
    return SimpleNamespace(env=env, headers=headers, path="/api/property/occupancies/occ-a")


@pytest.fixture
def read_chain(env):
    node = Node()
    reader = ResidenceStatusReader(env.settings, transport=httpx.MockTransport(node), clock=lambda: env.clock.now)
    env.svc.residence_status = reader
    issue = ResidenceIssue("issue-a", "occ-a", 1, REGISTRY, SUBINDEX, EXPIRY, "issued", None,
                           TX, hashlib.sha256(HOLDER).hexdigest())
    return node, reader, issue


def revoke(house, version=1, key="property-revoke"):
    return house.env.client.post(house.path + "/revoke", headers={**house.headers, "Idempotency-Key": key},
                                 json={"expectedVersion": version})


def supplement(house, booking_id, *, headers=None):
    return house.env.client.post(
        house.path + "/verify-residence-holder", headers=house.headers if headers is None else headers,
        json={"expectedVersion": 1, "bookingId": booking_id},
    )


def at_entry(env, booking_id):
    env.clock.now = datetime.fromisoformat(booking(env, booking_id)["start_utc"])


def test_revoke_is_property_owned_and_versioned_and_replays_original_result(house):
    env = house.env
    error(env.client.post(house.path + "/revoke", headers=RENTER, json={"expectedVersion": 1}),
          403, "permission_denied")
    error(env.client.post(house.path + "/revoke", headers=house.headers, json={"expectedVersion": 1}),
          422, "invalid_input")
    with pytest.raises(DomainError) as mismatch:
        env.svc.revoke_occupancy(caller=PropertyCaller("different-property", ""), occupancy_id="occ-a",
                                 expected_version=1, operation_id="foreign")
    assert mismatch.value.status_code == 404
    error(revoke(house, version=2), 409, "stale_version")
    first = revoke(house)
    assert first.status_code == 200
    assert first.json() == {
        "ok": True, "occupancyId": "occ-a", "version": 2, "revokedAt": utc_text(NOW),
        "chainRevocationStatus": "not_requested",
    }
    assert revoke(house).json() == first.json()
    error(revoke(house, version=2), 409, "idempotency_conflict")
    assert all_rows(env, "occupancies")[0]["revoked_at"] == first.json()["revokedAt"]
    assert all_rows(env, "credential_issues")[0]["status"] == "revoked"
    assert all_rows(env, "credential_issuance_submissions")[0]["status"] == "issued"
    event, = all_rows(env, "audit_events", "event_type = 'property.occupancy_revoked'")
    assert event["outcome"] == "local_revoked" and json.loads(event["metadata_json"]) == {"version": 2}
    assert event["operation_id"] is None and event["request_id"] is None


def test_revoke_blocks_booking_and_entry_and_invalidates_only_pending_associated_challenges(house):
    env = house.env
    booked = make_booking(env, "before-revoke")["data"]["bookingId"]
    seed_other(env)
    unrelated = make_booking(env, "unrelated", hour=12, user=OTHER)["data"]["bookingId"]
    assert supplement(house, booked).status_code == 200
    request_id = make_draft(env, key="proof-before-revoke", hour=11)
    assert consent(env, request_id).status_code == 200
    presentation = wallet(env, proof_request(env, request_id))
    at_entry(env, booked)
    env.settings.zrent_enable_site_access = True
    assert details(env, booked).json()["allowedActions"] == ["start_entry"]
    with env.db.write_transaction() as conn:
        stamp, expiry = utc_text(env.clock.now), utc_text(env.clock.now + timedelta(seconds=60))
        conn.execute("INSERT INTO facility_access_terminals VALUES ('f1', 'soccer', 1, 1)")
        conn.execute("""INSERT INTO facility_terminal_challenges VALUES
                     ('f1-parent', 'f1', 'soccer', 1, 'f1-nonce-hash', 'v1', ?, ?, NULL)""", (stamp, expiry))
        conn.executemany("INSERT INTO facility_passkey_accounts VALUES (?, 'zrent.example', ?)",
                         ((RENTER["X-ZRent-User-Id"], b"a" * 32), (OTHER["X-ZRent-User-Id"], b"b" * 32)))
        conn.executemany("""
            INSERT INTO facility_entry_challenges (
                entry_challenge_id, terminal_challenge_id, booking_id, booking_version, user_id, rp_id, origin,
                passkey_ids_json, issue_id, occupancy_id, occupancy_version, challenge_digest, challenge_key_version,
                created_at, expires_at, consumed_at, invalidated_at
            )
            SELECT ?, 'f1-parent', b.booking_id, b.version, b.user_id, 'zrent.example', 'https://zrent.example',
                   '[]', l.issue_id, l.occupancy_id, 1, ?, 'v1', ?, ?, ?, ?
            FROM facility_bookings b JOIN facility_booking_residence_links l USING (booking_id)
            WHERE b.booking_id = ?
        """, (
            ("pending", "digest-1", stamp, expiry, None, None, booked),
            ("used", "digest-2", stamp, expiry, stamp, None, booked),
            ("invalid", "digest-3", stamp, expiry, None, utc_text(NOW), booked),
            ("unrelated", "digest-4", stamp, expiry, None, None, unrelated),
        ))
    result = revoke(house)
    assert result.status_code == 200
    assert details(env, booked).json()["allowedActions"] == []
    assert {row["entry_challenge_id"]: row["invalidated_at"] for row in all_rows(env, "facility_entry_challenges")} == {
        "pending": result.json()["revokedAt"], "used": None, "invalid": utc_text(NOW), "unrelated": None,
    }
    env.clock.now = NOW
    error(submit(env, request_id, presentation), 422, "residence_required")
    error(consent(env, make_draft(env, key="new-after-revoke", hour=11), key="after-revoke"), 422, "residence_required")


def test_revoked_issue_alone_blocks_facility_qualification(env):
    request_id = make_draft(env)
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE credential_issues SET status = 'revoked'")
    assert all_rows(env, "occupancies")[0]["revoked_at"] is None
    error(consent(env, request_id), 422, "residence_required")


@pytest.mark.parametrize(("wire", "status"), [
    (b"\0", "active"), (b"\1", "revoked"), (b"\2", "expired"), (b"\3", "unknown"),
    (b"\0\0", "unknown"),
])
def test_finalized_cis4_status_and_freshness(read_chain, wire, status):
    node, reader, issue = read_chain
    node.status = wire
    result = reader.read(issue, now=NOW)
    assert (result.status, result.source, result.queried_at) == (status, "chain", NOW)
    assert result.permits_use() is (status == "active")
    assert node.calls == [TX, "GetConsensusInfo", "InvokeInstance"]


@pytest.mark.parametrize(("registration", "consensus", "view", "expected"), [
    (1.15, 3.46, 3.17, "active"),  # Observed on Azure for a valid credential
    (1.15, 3.46, 5.1, "unknown"),  # View too old for a new booking
    (8.0, 6.5, 1.0, "unknown"),    # Whole lookup exceeded its transport budget
])
def test_chain_lookup_deadline_and_snapshot_freshness(read_chain, monkeypatch, registration, consensus, view, expected):
    node, reader, issue = read_chain
    elapsed = 0.0
    monkeypatch.setattr(residence_status, "monotonic", lambda: elapsed)
    reader.clock = lambda: NOW + timedelta(seconds=elapsed)

    def delayed(req):
        nonlocal elapsed
        elapsed += {TX: registration, "GetConsensusInfo": consensus, "InvokeInstance": view}[req.url.path.split("/")[-1]]
        return node(req)

    reader.transport = httpx.MockTransport(delayed)
    result = reader.read(issue, now=NOW)
    assert result.status == expected
    assert result.permits_use() is (expected == "active")
    elapsed += 2.0
    assert not result.permits_use()


def test_timeout_after_active_is_unknown_and_rejected_without_cached_fallback(house, read_chain):
    node, reader, issue = read_chain
    assert reader.read(issue, now=NOW).permits_use()
    node.fail = True
    assert reader.read(issue, now=NOW).status == "unknown"
    env = house.env
    request_id = make_draft(env)
    response = consent(env, request_id)
    error(response, 503, "registry_unavailable")
    assert response.json()["error"]["retryable"] is True
    assert node.calls.count("InvokeInstance") == 3
    node.fail = False
    assert consent(env, request_id).status_code == 200


@pytest.mark.parametrize("fault", ["stale_head", "wrong_network", "wrong_holder", "missing_registry"])
def test_invalid_chain_evidence_fails_closed(read_chain, fault):
    node, reader, issue = read_chain
    if fault == "stale_head":
        node.epoch -= timedelta(minutes=2)
    elif fault == "wrong_network":
        node.network = bytes(32)
    elif fault == "wrong_holder":
        node.registration_holder = bytes(32)
    else:
        reader.settings.zrent_residence_registry_index = None
    assert reader.read(issue, now=NOW).status == "unknown"
    assert "InvokeInstance" not in node.calls


def test_local_revocation_and_expiry_need_no_chain_query(read_chain):
    node, reader, issue = read_chain
    for record, now, expected in (
        (replace(issue, revoked_at=NOW.isoformat()), NOW, "revoked"),
        (replace(issue, status="revoked"), NOW, "revoked"),
        (issue, EXPIRY, "expired"),
        (replace(issue, status="pending_issuance"), NOW, "unknown"),
    ):
        result = reader.read(record, now=now)
        assert (result.status, result.source, result.permits_use()) == (expected, "local", False)
    assert not node.calls


def test_expired_query_result_cannot_authorize_even_if_active(monkeypatch):
    monkeypatch.setattr(residence_status, "monotonic", lambda: 6)
    assert not ResidenceStatus("active", NOW, "chain", started_at=0).permits_use()


def test_history_requires_property_and_matching_proof_then_entry_checks_current_state(house):
    env = house.env
    booked = make_booking(env, "history")["data"]["bookingId"]
    seed_other(env)
    other = make_booking(env, "other", user=OTHER, hour=11)["data"]["bookingId"]
    at_entry(env, booked)
    assert Settings(_env_file=None).zrent_enable_site_access is False
    env.settings.zrent_enable_site_access = True
    assert details(env, booked).json()["allowedActions"] == []
    error(supplement(house, booked, headers=RENTER), 403, "permission_denied")
    error(supplement(house, other), 422, "residence_required")
    assert not all_rows(env, "facility_verified_residence_links")

    state = SimpleNamespace(status="unknown")
    env.svc.residence_status.read = lambda issue, *, now: ResidenceStatus(state.status, now, "chain")
    error(supplement(house, booked), 503, "registry_unavailable")
    assert not all_rows(env, "facility_verified_residence_links")
    assert details(env, booked).json()["allowedActions"] == []
    state.status = "active"
    assert supplement(house, booked).json()["holderAssociationStatus"] == "verified"
    assert len(all_rows(env, "credential_issues")) == 2
    assert details(env, booked).json()["allowedActions"] == ["start_entry"]
    for state.status in ("revoked", "expired", "unknown"):
        assert details(env, booked).json()["allowedActions"] == []
    env.settings.zrent_enable_site_access = False
    state.status = "active"
    assert details(env, booked).json()["allowedActions"] == []


def test_new_finalized_registration_adds_association_only_after_matching_wallet(env):
    with env.db.write_transaction() as conn:
        conn.execute("UPDATE credential_issuance_submissions SET registration_verified_at = ?", (NOW.isoformat(),))
    assert not all_rows(env, "facility_verified_residence_links")
    booked = make_booking(env, "newly-registered")["data"]["bookingId"]
    link, = all_rows(env, "facility_verified_residence_links")
    assert link["issue_id"] == "issue-a" and link["user_id"] == RENTER["X-ZRent-User-Id"]
    at_entry(env, booked)
    env.settings.zrent_enable_site_access = True
    assert details(env, booked).json()["allowedActions"] == ["start_entry"]


def test_verifier_did_suffix_matches_registration_ed25519_key_not_wallet_address(read_chain):
    node, reader, issue = read_chain
    statement = build_residence_statement(("B02",))
    cid = f"did:ccd:testnet:sci:{REGISTRY}:{SUBINDEX}/credentialEntry/{HOLDER_KEY}"
    receipt = verify_business_layer(
        verifier_response={"challenge": "abc", "credentialStatements": [
            {"id": cid, "type": ["Residence"], "statement": [statement]},
        ]},
        expected_challenge="abc", expected_registry_index=REGISTRY, expected_registry_subindex=SUBINDEX,
        expected_credential_type="Residence", expected_statement=statement,
    )
    assert receipt.holder_key_hash == issue.holder_key_hash
    assert reader.read(issue, now=NOW).permits_use()
    assert "InvokeInstance" in node.calls
