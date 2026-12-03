"""Facility access protocol tests using signed WebAuthn responses and isolated SQLite."""

import hashlib
import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from hmac import compare_digest
from threading import Barrier, Event
from types import SimpleNamespace

import cbor2
import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from pydantic import SecretStr
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, generate_challenge
from webauthn.helpers.cose import COSEAlgorithmIdentifier, COSECRV, COSEKTY
from webauthn.helpers.structs import ClientDataType

from app.api.facility_access import _omit_access_protocol_paths
from app.business import facility_access
from app.business.facility_time import utc_text
from app.db.database import Database
from app.issuer.residence_status import ResidenceStatusReader
from app.main import create_app
from test_facilities_d2 import NOW, error
from test_facilities_d3 import consent, env, offer, submit
from test_facilities_d4 import CANCEL, all_rows, booking, details, make_booking, make_change, prepare_reschedule
from test_facilities_f1 import HOLDER, TX, Node, revoke, supplement
from test_parking_reviews import OTHER, RENTER


ORIGIN = "https://zrent.example"
RP = "zrent.example"
GATEWAY = "f2-verified-session-gateway-" * 2
TERMINAL_TOKENS = {name: f"test-f2-terminal-{name}-credential-01234567890" for name in ("a", "b", "c")}
PASSKEY_OPTIONS = "/api/access/passkeys/options"
PASSKEYS = "/api/access/passkeys"
TERMINALS = "/api/access/terminal-challenges"
ENTRY_EVENTS = "facility_entry_events"
ENTRY_CHALLENGES = "facility_entry_challenges"
TERMINAL_CHALLENGES = "facility_terminal_challenges"


class Authenticator:
    """Software authenticator for real ES256 signatures and WebAuthn wire structures."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = generate_challenge()[:32]

    def _client(self, kind, options, origin, cross_origin):
        return json.dumps({
            "type": kind.value, "challenge": options["publicKey"]["challenge"],
            "origin": origin, "crossOrigin": cross_origin,
        }, separators=(",", ":")).encode()

    def _auth_data(self, rp, flags, count):
        return hashlib.sha256(rp.encode()).digest() + bytes([flags]) + count.to_bytes(4, "big")

    def _wire(self, client, **response):
        credential_id = bytes_to_base64url(self.credential_id)
        return {"id": credential_id, "rawId": credential_id, "type": "public-key",
                "response": {"clientDataJSON": bytes_to_base64url(client), **response}, "clientExtensionResults": {}}

    def registration(self, options, *, origin=ORIGIN, rp=RP, flags=0x45, count=0, cross_origin=False,
                     algorithm=COSEAlgorithmIdentifier.ECDSA_SHA_256, statement=None):
        client = self._client(ClientDataType.WEBAUTHN_CREATE, options, origin, cross_origin)
        point = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: COSEKTY.EC2, 3: algorithm, -1: COSECRV.P256,
                           -2: point.x.to_bytes(32, "big"), -3: point.y.to_bytes(32, "big")})
        auth = self._auth_data(rp, flags, count) + bytes(16) + len(self.credential_id).to_bytes(2, "big")
        attestation = cbor2.dumps({"fmt": "none", "attStmt": statement or {},
                                  "authData": auth + self.credential_id + cose})
        return {"registrationId": options["registrationId"],
                "credential": self._wire(client, attestationObject=bytes_to_base64url(attestation))}

    def assertion(self, options, *, origin=ORIGIN, rp=RP, flags=0x05, count=1, cross_origin=False,
                  user_handle=None, signing_key=None):
        client = self._client(ClientDataType.WEBAUTHN_GET, options, origin, cross_origin)
        auth = self._auth_data(rp, flags, count)
        signature = (signing_key or self.key).sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        response = self._wire(client, authenticatorData=bytes_to_base64url(auth),
                              signature=bytes_to_base64url(signature), userHandle=user_handle)
        return {"entryChallengeId": options["entryChallengeId"], "assertion": response}


def renter(user=RENTER):
    return {**user, "Origin": ORIGIN, "X-ZRent-Access-Gateway-Token": GATEWAY}


def terminal(name="a"):
    return {"X-ZRent-Terminal-Token": TERMINAL_TOKENS[name]}


def post(access, path, key, body, headers=None):
    return access.client.post(path, headers={**(renter() if headers is None else headers), "Idempotency-Key": key}, json=body)


def data(response, status):
    assert response.status_code == status, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def options(access, key="registration", headers=None):
    return data(post(access, PASSKEY_OPTIONS, key, {}, headers), 201)


def register(access, auth=None, *, key="registration", user=RENTER, flags=0x45, count=0):
    auth = auth or Authenticator()
    created = options(access, key, renter(user))
    data(post(access, PASSKEYS, key, auth.registration(created, flags=flags, count=count), renter(user)), 201)
    return auth, created["publicKey"]["user"]["id"]


def scan(access, key="terminal", name="a"):
    return data(post(access, TERMINALS, key, {}, terminal(name)), 201)


def entry_path(booking_id, suffix="entry"):
    return f"/api/bookings/{booking_id}/{suffix}"


def exchange(access, booking_id, parent, key="derive", version=1, headers=None):
    return post(access, entry_path(booking_id, "entry-options"), key,
                {**parent["scanPayload"], "expectedVersion": version}, headers)


def poll(access, parent, name="a"):
    return access.client.get(f"{TERMINALS}/{parent['terminalChallengeId']}/result", headers=terminal(name))


@pytest.fixture
def access(env):
    settings = env.settings.model_copy(update={
        "zrent_enable_site_access": True, "zrent_access_rp_id": RP, "zrent_access_origin": ORIGIN,
        "zrent_access_gateway_token": SecretStr(GATEWAY), "zrent_access_key_version": "v1",
        "zrent_access_keys": SecretStr(json.dumps({"v1": "23" * 32, "v2": "87" * 32})),
        "zrent_access_terminals": SecretStr(json.dumps({
            name: {"facilityId": "gym" if name == "c" else "soccer", "enabled": True, "version": 1,
                   "tokenSha256": hashlib.sha256(token.encode()).hexdigest()}
            for name, token in TERMINAL_TOKENS.items()
        })),
        "zrent_property_service_token": SecretStr(GATEWAY + "-property"),
    })
    with env.db.write_transaction() as conn:
        for table in ("credential_issue_receipts", "credential_issuance_submissions"):
            conn.execute(f"UPDATE {table} SET transaction_hash = ? WHERE issue_id = 'issue-a'", (TX,))
    app = create_app(settings=settings, verifier=env.verifier, facility_clock=lambda: env.clock.now)
    node = Node()

    def transport(request):
        node.epoch = env.clock.now
        return node(request)

    svc = app.state.zrent_service
    svc.residence_status = ResidenceStatusReader(
        settings, transport=httpx.MockTransport(transport), clock=lambda: env.clock.now,
    )
    with TestClient(app, base_url=ORIGIN) as client:
        yield SimpleNamespace(
            client=client, env=env, svc=svc, settings=settings, node=node, db=svc.db,
            house=SimpleNamespace(env=SimpleNamespace(client=client),
                                  headers={"X-ZRent-Property-Token": GATEWAY + "-property"},
                                  path="/api/property/occupancies/occ-a"),
        )


def booked(access, *, associate=True, hour=10):
    booking_id = make_booking(access.env, f"booking-{hour}", hour=hour)["data"]["bookingId"]
    if associate:
        assert_association(access, booking_id)
    start = datetime.fromisoformat(booking(access.env, booking_id)["start_utc"])
    access.env.clock.now = start - timedelta(minutes=10)
    return booking_id, start


def assert_association(access, booking_id):
    response = supplement(access.house, booking_id)
    assert response.status_code == 200, response.text


@pytest.fixture
def ready(access):
    booking_id, start = booked(access)
    auth, handle = register(access)
    parent = scan(access)
    child = data(exchange(access, booking_id, parent), 201)
    return SimpleNamespace(access=access, booking_id=booking_id, start=start, auth=auth,
                           handle=handle, parent=parent, child=child)


def entry(ready, key="allow", body=None, headers=None):
    return post(ready.access, entry_path(ready.booking_id), key, body or ready.auth.assertion(ready.child), headers)


def test_disabled_by_default_and_all_six_routes_gate_on_both_switches(access):
    assert access.client.get("/health").json()["siteAccessEnabled"] is True
    for switch in ("zrent_enable_site_access", "zrent_enable_facilities"):
        setattr(access.settings, switch, False)
        assert access.client.get("/health").json()["siteAccessEnabled"] is False
        for path in (PASSKEY_OPTIONS, PASSKEYS, TERMINALS, entry_path("x"), entry_path("x", "entry-options")):
            error(access.client.post(path), 422, "unsupported_action")
        error(access.client.get(f"{TERMINALS}/x/result"), 422, "unsupported_action")
        setattr(access.settings, switch, True)


def test_authentication_csrf_tls_and_restricted_terminal_identity(access):
    error(post(access, PASSKEY_OPTIONS, "bad", {}, RENTER), 401, "unauthenticated")
    error(post(access, PASSKEY_OPTIONS, "bad", {}, {**renter(), "Origin": "https://other.example"}),
          403, "permission_denied")
    error(post(access, PASSKEY_OPTIONS, "bad", {}, {**renter(), "X-ZRent-Service-Token": "agent"}),
          403, "permission_denied")
    error(post(access, PASSKEY_OPTIONS, "bad", {}, terminal()), 403, "permission_denied")
    error(post(access, TERMINALS, "bad", {}, renter()), 401, "unauthenticated")
    error(post(access, TERMINALS, "bad", {"terminalId": "b", "facilityId": "gym"}, terminal()), 422, "invalid_input")
    with TestClient(access.client.app, base_url="http://zrent.example") as insecure:
        error(insecure.post(PASSKEY_OPTIONS, headers={**renter(), "Idempotency-Key": "tls"}, json={}),
              403, "permission_denied")
    assert not all_rows(access, "facility_terminal_challenges")


def test_registration_challenge_binding_replay_and_rp_handle(access):
    auth = Authenticator()
    first = options(access)
    second = options(access, "different")
    other = options(access, headers=renter(OTHER))
    pk = first["publicKey"]
    assert len(base64url_to_bytes(pk["challenge"])) == len(base64url_to_bytes(pk["user"]["id"])) == 32
    assert pk["user"] == second["publicKey"]["user"] and pk["user"] != other["publicKey"]["user"]
    assert pk["challenge"] != second["publicKey"]["challenge"]
    assert pk["pubKeyCredParams"] == [{"type": "public-key", "alg": -7}]
    assert (pk["rp"]["id"], pk["attestation"], pk["timeout"]) == (RP, "none", 120000)
    assert pk["authenticatorSelection"]["userVerification"] == "required"
    assert data(post(access, PASSKEY_OPTIONS, "registration", {}), 200) == first
    body = auth.registration(first)
    error(post(access, PASSKEYS, "cross-user", body, renter(OTHER)), 404, "not_found_or_not_owned")
    error(post(access, PASSKEYS, "bad", {**body, "registrationId": second["registrationId"]}),
          422, "entry_verification_failed")
    registered = data(post(access, PASSKEYS, "register", body), 201)
    assert data(post(access, PASSKEYS, "register", body), 200) == registered
    assert data(post(access, PASSKEY_OPTIONS, "registration", {}), 200) == first
    error(post(access, PASSKEYS, "another-key", body), 409, "challenge_already_consumed")
    error(post(access, PASSKEYS, "register", auth.registration(second)), 409, "idempotency_conflict")
    error(post(access, PASSKEYS, "duplicate", auth.registration(other), renter(OTHER)), 409, "passkey_already_registered")
    access.env.clock.now += timedelta(seconds=120)
    error(post(access, PASSKEYS, "expired", auth.registration(second)), 410, "entry_challenge_expired")
    error(post(access, PASSKEY_OPTIONS, "different", {}), 410, "entry_challenge_expired")
    assert len(all_rows(access, "facility_passkeys")) == 1


@pytest.mark.parametrize("changes", [
    {"flags": 0x41}, {"flags": 0x44}, {"origin": "https://bad.example"}, {"rp": "other.example"},
    {"cross_origin": True}, {"algorithm": COSEAlgorithmIdentifier.EDDSA}, {"statement": {"unexpected": "value"}},
])
def test_registration_rejects_invalid_webauthn(access, changes):
    first = options(access)
    error(post(access, PASSKEYS, "bad", Authenticator().registration(first, **changes)),
          422, "entry_verification_failed")
    assert not all_rows(access, "facility_passkeys")
    assert all_rows(access, "facility_passkey_registration_challenges")[0]["consumed_at"] is None


def test_terminal_nonce_ttl_rotation_and_authorization(access, caplog):
    first = scan(access)
    nonce = first["scanPayload"]["nonce"]
    stored, = all_rows(access, TERMINAL_CHALLENGES)
    assert datetime.fromisoformat(stored["expires_at"]) - datetime.fromisoformat(stored["created_at"]) == timedelta(seconds=60)
    assert len(base64url_to_bytes(nonce)) == 32 and stored["nonce_key_version"] == "v1"
    assert stored["nonce_digest"] == hashlib.sha256(base64url_to_bytes(nonce)).hexdigest()
    assert nonce not in repr(stored) + caplog.text
    business = access.client.app.state.facility_access
    business.deployment = replace(business.deployment, key_version="v2")
    assert data(post(access, TERMINALS, "terminal", {}, terminal()), 200) == first
    assert scan(access, key="terminal", name="b")["scanPayload"] != first["scanPayload"]
    assert all_rows(access, TERMINAL_CHALLENGES)[1]["nonce_key_version"] == "v2"
    error(poll(access, first, "b"), 404, "not_found_or_not_owned")
    access.env.clock.now += timedelta(seconds=60)
    error(post(access, TERMINALS, "terminal", {}, terminal()), 410, "entry_challenge_expired")
    assert data(poll(access, first), 200)["result"] == "expired"


def test_derived_challenge_binding_digest_nonce_and_idempotency(ready, monkeypatch):
    a, bk = ready.access, ready.booking_id
    child, = all_rows(a, ENTRY_CHALLENGES)
    parent, = all_rows(a, TERMINAL_CHALLENGES)
    assertions = []

    def observe(left, right):
        assertions.append((left, right))
        return compare_digest(left, right)

    monkeypatch.setattr(facility_access, "compare_digest", observe)
    assert data(exchange(a, bk, ready.parent), 200) == ready.child
    expected = base64url_to_bytes(ready.child["publicKey"]["challenge"])
    assert child["challenge_digest"] == hashlib.sha256(expected).hexdigest()
    assert (child["terminal_challenge_id"], child["booking_id"], child["booking_version"], child["user_id"],
            child["rp_id"], child["origin"], child["challenge_key_version"]) == (
        parent["terminal_challenge_id"], bk, 1, RENTER["X-ZRent-User-Id"], RP, ORIGIN, "v1",
    )
    assert child["expires_at"] == parent["expires_at"]
    assert (parent["nonce_digest"], parent["nonce_digest"]) in assertions
    assert expected.hex() not in repr(child)
    bad = {**ready.parent, "scanPayload": {**ready.parent["scanPayload"], "nonce": bytes_to_base64url(bytes(32))}}
    error(exchange(a, bk, bad, key="bad-nonce"), 404, "not_found_or_not_owned")
    wrong_facility = scan(a, name="c")
    error(exchange(a, bk, wrong_facility, key="wrong-facility"), 404, "not_found_or_not_owned")
    error(exchange(a, bk, ready.parent, headers=renter(OTHER)), 404, "not_found_or_not_owned")
    error(exchange(a, bk, ready.parent, version=2), 409, "idempotency_conflict")
    error(exchange(a, bk, ready.parent, key="new", version=2), 409, "stale_version")


def test_entry_options_require_passkey_residence_and_left_closed_window(access):
    bk, start = booked(access, associate=False)
    access.env.clock.now -= timedelta(milliseconds=1)
    parent = scan(access)
    error(exchange(access, bk, parent), 409, "entry_window_closed")
    access.env.clock.now = start - timedelta(minutes=10)
    error(exchange(access, bk, parent), 422, "passkey_required")
    register(access)
    error(exchange(access, bk, parent), 422, "residence_required")
    assert_association(access, bk)
    data(exchange(access, bk, parent), 201)


def test_child_is_capped_by_booking_end_and_end_is_excluded(access):
    bk, start = booked(access)
    auth, _ = register(access)
    end = start + timedelta(hours=1)
    access.env.clock.now = end - timedelta(seconds=5)
    parent = scan(access)
    child = data(exchange(access, bk, parent), 201)
    assert datetime.fromisoformat(child["expiresAt"]) == end
    assert child["publicKey"]["timeout"] == 5000
    access.env.clock.now = end
    error(exchange(access, bk, parent, key="ended"), 409, "entry_window_closed")
    error(exchange(access, bk, parent), 410, "entry_challenge_expired")
    error(post(access, entry_path(bk), "ended", auth.assertion(child)), 409, "entry_window_closed")


@pytest.mark.parametrize("failure", ["signature", "up", "uv", "rp", "origin", "frame", "handle", "owner"])
def test_invalid_assertions_leave_both_challenges_reusable(ready, failure):
    a = ready.access
    other = Authenticator()
    changes = {
        "signature": {"signing_key": other.key}, "up": {"flags": 0x04}, "uv": {"flags": 0x01},
        "rp": {"rp": "other.example"}, "origin": {"origin": "https://other.example"},
        "frame": {"cross_origin": True}, "handle": {"user_handle": bytes_to_base64url(bytes(32))},
    }
    if failure == "owner":
        register(a, other, key="other-passkey", user=OTHER)
        bad = other.assertion(ready.child)
    else:
        bad = ready.auth.assertion(ready.child, **changes[failure])
    error(entry(ready, body=bad), 422, "entry_verification_failed")
    assert all_rows(a, TERMINAL_CHALLENGES)[0]["consumed_at"] is None
    assert all_rows(a, ENTRY_CHALLENGES)[0]["consumed_at"] is None
    assert not all_rows(a, ENTRY_EVENTS)
    data(entry(ready, body=ready.auth.assertion(ready.child, user_handle=ready.handle)), 200)


def test_get_result_truth_table_replay_counter_and_privacy(ready, caplog):
    a = ready.access
    caplog.set_level("INFO", logger="httpx")
    parent = ready.parent
    body = ready.auth.assertion(ready.child)
    empty = {"ok": True, "facilityId": "soccer", "startAt": None, "endAt": None}
    assert data(poll(a, parent), 200) == {**empty, "result": "pending"}
    error(poll(a, parent, "b"), 404, "not_found_or_not_owned")
    later_parent = scan(a, "another-parent")
    first = data(entry(ready, body=body), 200)
    assert set(first) == set(empty) | {"result"}
    assert data(entry(ready, body=body), 200) == data(poll(a, parent), 200) == first
    error(entry(ready, key="replay", body=body), 409, "challenge_already_consumed")
    error(exchange(a, ready.booking_id, later_parent, key="entered"), 409, "entry_already_used")
    assert all_rows(a, "facility_passkeys")[0]["sign_count"] == 1
    assert len(all_rows(a, ENTRY_EVENTS)) == 1
    assert details(a.env, ready.booking_id).json()["allowedActions"] == ["prepare_cancel", "prepare_reschedule"]
    a.node.fail = True
    assert data(poll(a, parent), 200) == {**empty, "result": "denied"}
    a.node.fail = False
    a.node.status = b"\x01"
    assert data(poll(a, parent), 200) == {**empty, "result": "denied"}
    a.env.clock.now += timedelta(seconds=60)
    assert data(poll(a, later_parent), 200) == {**empty, "result": "expired"}
    assert data(poll(a, parent), 200) == {**empty, "result": "denied"}
    assert len(all_rows(a, ENTRY_EVENTS)) == 1
    op = all_rows(a, "operations", "action IN ('passkey_options','passkey_register','terminal_challenge','entry_options','entry')")
    assert all(row["result_json"] is None for row in op)
    logged = json.dumps(all_rows(a, "audit_events") + op) + caplog.text
    for raw in (parent["scanPayload"]["nonce"], body["assertion"]["id"], body["assertion"]["response"]["signature"],
                ready.handle, TX, HOLDER.hex(), ready.child["publicKey"]["challenge"]):
        assert raw not in logged
    result_path = f"{TERMINALS}/{parent['terminalChallengeId']}/result?nonce={parent['scanPayload']['nonce']}"
    for path, safe in ((result_path, False), (entry_path(ready.booking_id), False), ("/api/rooms", True)):
        record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s %s %s %s %s",
                                   ("client", "GET", path, "1.1", 200), None)
        assert _omit_access_protocol_paths(record) is safe


def test_result_denies_when_local_occupancy_or_terminal_version_changes(ready):
    a = ready.access
    data(entry(ready), 200)
    assert data(poll(a, ready.parent), 200)["result"] == "allowed"
    with a.db.write_transaction() as conn:
        conn.execute("UPDATE facility_access_terminals SET version = 2 WHERE terminal_id = 'a'")
    assert data(poll(a, ready.parent), 200)["result"] == "denied"
    with a.db.write_transaction() as conn:
        conn.execute("UPDATE facility_access_terminals SET version = 1 WHERE terminal_id = 'a'")
    alternate = scan(a, "terminal-removed", name="b")
    business = a.client.app.state.facility_access
    deployment = business.deployment
    business.deployment = replace(deployment, terminals={name: term for name, term in deployment.terminals.items()
                                                        if name != "b"})
    error(exchange(a, ready.booking_id, alternate, key="inactive-terminal"), 409, "stale_version")
    response = revoke(a.house)
    assert response.status_code == 200, response.text
    assert data(poll(a, ready.parent), 200)["result"] == "denied"
    assert len(all_rows(a, ENTRY_EVENTS)) == 1


def test_sync_zero_count_and_anomalous_nonzero_counts(access):
    bk, _ = booked(access)
    auth, _ = register(access, key="sync", flags=0x5D)
    counted, _ = register(access, key="counter", count=8)
    parent = scan(access)
    child = data(exchange(access, bk, parent), 201)
    for count in (0, 7, 8):
        body = counted.assertion(child, count=count)
        error(post(access, entry_path(bk), "counted", body), 422, "entry_verification_failed")
    data(post(access, entry_path(bk), "sync", auth.assertion(child, count=0, flags=0x1D)), 200)
    assert sorted(p["sign_count"] for p in all_rows(access, "facility_passkeys")) == [0, 8]


def test_cross_terminal_and_booking_version_responses_do_not_interchange(ready):
    a, bk = ready.access, ready.booking_id
    child = data(exchange(a, bk, scan(a, name="b"), key="another-terminal"), 201)
    body = ready.auth.assertion(ready.child)
    error(entry(ready, body={**body, "entryChallengeId": child["entryChallengeId"]}),
          422, "entry_verification_failed")
    with a.db.write_transaction() as conn:
        conn.execute("UPDATE facility_bookings SET version = 2 WHERE booking_id = ?", (bk,))
    error(entry(ready, body=body), 409, "stale_version")
    renewed = data(exchange(a, bk, ready.parent, key="version2", version=2), 201)
    error(entry(ready, body={**body, "entryChallengeId": renewed["entryChallengeId"]}),
          422, "entry_verification_failed")
    data(entry(ready, body=ready.auth.assertion(renewed)), 200)


@pytest.mark.parametrize(("wire", "code", "status"), [
    (b"\x01", "residence_required", 422), (b"\x02", "residence_required", 422),
    (b"\x03", "registry_unavailable", 503), (b"\x00", "registry_unavailable", 503),
])
def test_final_chain_read_does_not_use_options_status(ready, monkeypatch, wire, code, status):
    a = ready.access
    a.node.status = wire
    if wire == b"\x00":
        actual = a.svc.residence_status.read

        def stale(issue, *, now):
            return replace(actual(issue, now=now), queried_at=now - timedelta(seconds=6))

        monkeypatch.setattr(a.svc.residence_status, "read", stale)
    old_calls = a.node.calls.count("InvokeInstance")
    error(entry(ready), status, code)
    assert a.node.calls.count("InvokeInstance") == old_calls + 1
    assert not all_rows(a, ENTRY_EVENTS)


@pytest.mark.parametrize("race", ["same_parent", "same_booking", "same_key"])
def test_concurrent_settlement_writes_once(ready, monkeypatch, race):
    a, bk = ready.access, ready.booking_id
    first = ready.auth.assertion(ready.child)
    second = first
    if race != "same_key":
        parent = ready.parent if race == "same_parent" else scan(a, "other-gate", name="b")
        other_child = data(exchange(a, bk, parent, key="concurrent"), 201)
        second = ready.auth.assertion(other_child)
    both = Barrier(2)
    original = a.svc.residence_status.read

    def concurrent(issue, *, now):
        status = original(issue, now=now)
        both.wait(timeout=10)
        return status

    monkeypatch.setattr(a.svc.residence_status, "read", concurrent)
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(entry, ready, key, body) for key, body in
                   (("first", first), ("first" if race == "same_key" else "second", second))]
        responses = [future.result(timeout=15) for future in futures]
    assert sorted(r.status_code for r in responses) == ([200, 200] if race == "same_key" else [200, 409])
    assert len(all_rows(a, ENTRY_EVENTS)) == 1
    assert sum(row["consumed_at"] is not None for row in all_rows(a, TERMINAL_CHALLENGES)) == 1
    assert sum(row["consumed_at"] is not None for row in all_rows(a, ENTRY_CHALLENGES)) == 1
    assert len(all_rows(a, "operations", "action = 'entry'")) == 1


@pytest.mark.parametrize("change", ["cancel", "reschedule", "revoke"])
def test_lifecycle_invalidates_pending_entry_in_same_transaction(ready, change):
    a, bk = ready.access, ready.booking_id
    if change == "cancel":
        request = make_change(a.env, CANCEL, bk, "cancel")["requestId"]
        assert consent(a.env, request).status_code == 200
    elif change == "reschedule":
        request, wallet = prepare_reschedule(a.env, bk, "move", offer(a.env, hour=11))
        response = submit(a.env, request, wallet)
        assert response.status_code == 200 and response.json()["businessStatus"] == "confirmed", response.text
    else:
        assert revoke(a.house).status_code == 200
    child, = all_rows(a, ENTRY_CHALLENGES)
    assert child["invalidated_at"] == utc_text(a.env.clock.now) and child["consumed_at"] is None
    error(entry(ready), 422 if change == "revoke" else 409,
          "residence_required" if change == "revoke" else "stale_version")
    assert not all_rows(a, ENTRY_EVENTS)


def test_revoke_during_final_verification_cannot_race_to_allowed(ready, monkeypatch):
    a = ready.access
    read = a.svc.residence_status.read
    chain_done, continue_entry = Event(), Event()

    def delayed(issue, *, now):
        status = read(issue, now=now)
        chain_done.set()
        assert continue_entry.wait(timeout=10)
        return status

    monkeypatch.setattr(a.svc.residence_status, "read", delayed)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(entry, ready)
        try:
            assert chain_done.wait(timeout=10)
            assert revoke(a.house).status_code == 200
        finally:
            continue_entry.set()
        error(future.result(timeout=10), 422, "residence_required")
    assert not all_rows(a, ENTRY_EVENTS)


def test_limits_per_principal_and_safe_errors(ready, monkeypatch, caplog):
    a, bk = ready.access, ready.booking_id
    private = "test-locator-credential-secret"

    def internal_error(issue, *, now):
        raise RuntimeError(private)

    monkeypatch.setattr(a.svc.residence_status, "read", internal_error)
    result = entry(ready)
    error(result, 503, "registry_unavailable")
    assert private not in result.text + caplog.text
    body = ready.auth.assertion(ready.child)
    body["assertion"]["response"][private] = private
    for attempt in range(9):
        response = entry(ready, key=f"bad-{attempt}", body=body)
        error(response, 422, "invalid_input")
        assert private not in response.text
    error(entry(ready), 429, "rate_limited")
    error(entry(ready, headers=renter(OTHER)), 404, "not_found_or_not_owned")
    # Registration options, register and entry-options consumed three query slots.
    for _ in range(27):
        data(post(a, PASSKEY_OPTIONS, "registration", {}), 200)
    response = exchange(a, bk, ready.parent)
    error(response, 429, "rate_limited")
    assert response.headers["Retry-After"] == "60"
    options(a, headers=renter(OTHER))
    for _ in range(29):
        data(poll(a, ready.parent), 200)
    error(post(a, TERMINALS, "limited", {}, terminal()), 429, "rate_limited")
    scan(a, name="b")
    audit = all_rows(a, "audit_events", "outcome = 'rate_limited'")
    assert {json.loads(row["metadata_json"])["action"] for row in audit} == {"entry", "entry_options", "terminal_challenge"}
    assert private not in json.dumps(audit)
    a.env.clock.now += timedelta(seconds=60)
    data(post(a, PASSKEY_OPTIONS, "registration", {}), 200)


def test_additive_access_schema_reopens_a_pre_f2_database(env):
    bk = make_booking(env, "pre-f2")["data"]["bookingId"]
    previous = booking(env, bk)
    with env.db.write_transaction() as conn:
        for table in (ENTRY_EVENTS, ENTRY_CHALLENGES, TERMINAL_CHALLENGES, "facility_passkeys",
                      "facility_passkey_registration_challenges", "facility_passkey_accounts", "facility_access_terminals"):
            conn.execute(f"DROP TABLE {table}")
    reopened = Database(env.settings.zrent_db_path)
    Database(env.settings.zrent_db_path)
    with reopened.read() as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("SELECT count(*) FROM facility_entry_events").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM facility_passkey_accounts").fetchone()[0] == 0
    assert booking(env, bk) == previous


def test_event_unique_booking_constraint_even_with_different_parent(ready):
    a = ready.access
    parent = scan(a, key="second-terminal")
    child = data(exchange(a, ready.booking_id, parent, key="second-derive"), 201)
    data(entry(ready), 200)
    with pytest.raises(sqlite3.IntegrityError, match="facility_entry_events.booking_id"):
        with a.db.write_transaction() as conn:
            conn.execute("""
                INSERT INTO facility_entry_events SELECT 'another-event', ?, ?, booking_id, booking_version,
                    facility_id, start_utc, end_utc, decided_at, outcome FROM facility_entry_events
            """, (parent["terminalChallengeId"], child["entryChallengeId"]))
