import hashlib
import json
from datetime import datetime

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pydantic import HttpUrl, SecretStr

from app.issuer.claim_transport import account_bytes
from app.issuer.wallet_claims import KINDS
from test_payments import RENTER, OTHER, PROPERTY, RECIPIENT, PAYER, make_app
from test_renter_residency_history import payment_intent


BASE = "/api/credential-claims"
HOLDER = "did:ccd:testnet:pkc:" + "cd" * 32
TX = "be" * 32


@pytest.mark.parametrize(("kind", "field", "typ"), [
    ("income", "monthlyIncome", "integer"), ("residence", "buildingId", "string"),
])
def test_wallet_loads_public_credential_documents(system, kind, field, typ):
    from app.issuer.credential_resources import PREFIX, PUBLIC_ORIGIN

    client = system[0]
    origin = {"Origin": "chrome-extension://wallet-test"}
    docs = {}
    for name in ("schema", "metadata"):
        path = f"{PREFIX}{kind}-{name}.json"
        preflight = client.options(path, headers={
            **origin, "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "access-control-allow-origin",
        })
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == "*"
        response = client.get(path, headers={**origin, "Access-Control-Allow-Origin": "*"})
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "*"
        docs[name] = response.json()
    schema = docs["schema"]
    assert schema["$id"] == PUBLIC_ORIGIN + PREFIX + kind + "-schema.json"
    assert schema["description"]
    subject = schema["properties"]["credentialSubject"]["properties"]
    assert subject["id"]["title"] and subject["id"]["type"] == "string"
    assert subject["attributes"]["properties"][field]["type"] == typ
    assert subject["attributes"]["properties"][field]["title"]
    assert docs["metadata"]["logo"]["url"] == PUBLIC_ORIGIN + "/zrent-logo.webp"
    assert docs["metadata"]["backgroundColor"] and docs["metadata"]["title"]
    assert client.get(BASE + "/prepare", headers=origin).headers.get("access-control-allow-origin") != "*"


@pytest.fixture
def system(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    s = app.state.wallet_claims
    cfg = s.settings
    cfg.zrent_issuer_bridge_url = HttpUrl("http://127.0.0.1:8100")
    cfg.zrent_issuer_bridge_token = SecretStr("x" * 40)
    cfg.zrent_issuer_service_token = SecretStr("test-issuer-token")
    cfg.zrent_income_schema_url = cfg.zrent_residence_schema_url = 'data:,{"type":"object"}'
    cfg.zrent_income_metadata_url = cfg.zrent_residence_metadata_url = "https://example.test/metadata"
    signing_key = Ed25519PrivateKey.generate()
    public = signing_key.public_key().public_bytes_raw().hex()
    def keys(url, **kwargs):
        assert url.endswith("/keyAccounts/" + public) and kwargs["params"] == {"onlySimple":"y"}
        return httpx.Response(200, json=[{"address":PAYER,"credential_index":0,"key_index":0,"is_simple_account":True,
                                          "public_key":{"schemeId":"Ed25519","verifyKey":public}}],request=httpx.Request("GET",url))
    monkeypatch.setattr(httpx, "get", keys)
    return TestClient(app), s, signing_key


def invitation(client, kind="income"):
    res = client.post("/api/property/credential-invitations", headers=PROPERTY,
                      json={"kind":kind,"walletAccount":PAYER,"renterId":RENTER["X-ZRent-User-Id"]})
    assert res.status_code == 201, res.text
    assert res.headers["cache-control"] == "no-store"
    return res.json()["invitationToken"]


def prepare(client, token=None, kind="income", user=RENTER):
    payload = {"kind":kind,"walletAccount":PAYER}
    if token:
        payload["invitationToken"] = token
    return client.post(BASE+"/prepare",headers=user,json=payload)


def sign(client, key, card, token=None, user=RENTER):
    cid, message = card["claimId"], card["challenge"]
    digest = hashlib.sha256(account_bytes(PAYER) + bytes(8) + message.encode()).digest()
    payload = {"challenge":message,"signature":{"0":{"0":key.sign(digest).hex()}},
               "accountPublicKey":key.public_key().public_bytes_raw().hex()}
    if token:
        payload["invitationToken"] = token
    return client.post(f"{BASE}/{cid}/authorize",headers=user,json=payload)


def registration(row, credential_type):
    key = bytes.fromhex(HOLDER.rsplit(":",1)[1])
    expiry = int(datetime.fromisoformat(row["valid_until"]).timestamp()*1000)
    message = key + bytes(9) + bytes([1]) + expiry.to_bytes(8,"little")
    tag = credential_type.encode()
    event = b"\xf9" + key + bytes(3) + bytes([len(tag)]) + tag
    return {"status":"finalized","transactionHash":TX,"outcome":"success","trace":[{
        "type":"updated","receiveName":"credential_registry.registerCredential","address":{"index":row["registry_index"],"subindex":row["registry_subindex"]},
        "message":message.hex(),"events":[event.hex()]}]}


def test_wallet_ownership_invite_limits_and_expiry(system, monkeypatch):
    c,s,key = system
    assert prepare(c).status_code == 403
    assert c.post("/api/property/credential-invitations",headers=RENTER,json={
        "kind":"income","walletAccount":PAYER,"renterId":"x"}).status_code == 403
    token = invitation(c)
    assert prepare(c,token,user=OTHER).status_code == 403
    assert c.post(BASE+"/prepare",headers=RENTER,json={
        "kind":"income","walletAccount":RECIPIENT,"invitationToken":token}).status_code == 403
    assert c.post(BASE+"/prepare",headers=RENTER,json={
        "kind":"income","walletAccount":PAYER,"invitationToken":token,"monthlyIncome":99999}).status_code == 422
    card = prepare(c,token).json()
    assert card["credential"]["credentialSubject"]["attributes"] == {"monthlyIncome":22500}
    invalid = {**card,"challenge":card["challenge"].replace("income","residence")}
    assert sign(c,key,invalid,token).status_code == 403
    assert sign(c,key,card,token,user=OTHER).status_code == 404
    assert sign(c,key,card).status_code == 403
    fake = {"challenge":card["challenge"],"signature":{"0":{"0":"00"*64}},"accountPublicKey":key.public_key().public_bytes_raw().hex(),"invitationToken":token}
    assert c.post(f"{BASE}/{card['claimId']}/authorize",headers=RENTER,json=fake).status_code == 403
    signed = sign(c,key,card,token)
    assert signed.status_code == 200, signed.text
    assert signed.json() == sign(c,key,card,token).json()
    s.settings.zrent_public_demo_income_daily_limit = 1
    other = prepare(c,user=OTHER).json()
    assert sign(c,key,other,user=OTHER).status_code == 409
    s.settings.zrent_concordium_network = "mainnet"
    assert prepare(c,token).status_code == 503


def test_public_allowance_checked_after_wallet_signature(system):
    c,s,key = system
    s.settings.zrent_public_demo_income_daily_limit = 1
    card = prepare(c).json()
    # One independently authorized wallet already used today's allowance.
    from app.issuer.wallet_claims import now, stamp
    with s.db.write_transaction() as db:
        db.execute("""INSERT INTO wallet_credential_claims
            (claim_id,user_id,wallet_account,kind,scope,registry_index,created_at,valid_from,valid_until,
             invitation_required,authorized_at) VALUES('wc_other','another',?,'income','income',13235,?,?,?,0,?)""",
                   (RECIPIENT,stamp(now()),stamp(now()),card["expiresAt"],stamp(now())))
    blocked = sign(c,key,card)
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "demo_income_limit"
    assert sign(c,key,card,invitation(c)).status_code == 200


def test_wrong_registration_and_definite_pre_send_retry(system, monkeypatch):
    c,s,key = system
    token = invitation(c)
    card = prepare(c,token).json()
    session = sign(c,key,card,token).json()
    url = BASE+"/"+card["claimId"]
    sent = []
    def bridge(operation,payload):
        sent.append((operation,payload))
        if len(sent) == 1:
            return {"status":"not_submitted"}
        return {"status":"submitted","transactionHash":TX,"holderDid":HOLDER,"proof":{},"randomness":{}}
    monkeypatch.setattr(s.transport,"bridge",bridge)
    assert c.post(url+"/issue",headers=RENTER,json={**session,"holderDid":HOLDER}).status_code == 200
    assert len(sent) == 2 and sent[0] == sent[1]
    with s.db.read() as db:
        row = db.execute("SELECT * FROM wallet_credential_claims").fetchone()
    monkeypatch.setattr(s.transport,"finality",lambda tx:registration(row,"Residence"))
    assert c.post(url+"/status",headers=RENTER,json=session).json()["status"] == "rejected"
    assert c.post(url+"/saved",headers=RENTER,json=session).status_code == 409


@pytest.mark.parametrize("kind", ["income", "residence"])
def test_retry_after_wallet_callback_closed_keeps_claim_and_rejects_stale_callbacks(system, monkeypatch, kind):
    c, s, key = system
    if kind == "residence":
        intent = payment_intent(c, RENTER)
        with s.db.write_transaction() as db:
            db.execute("UPDATE payments SET status='confirmed',payer_address=? WHERE payment_id=?",
                       (PAYER, intent["paymentId"]))
        assert c.post("/api/me/residency/issue", headers=RENTER, json={}).status_code == 200
        token = None
    else:
        token = invitation(c)
    card = prepare(c, token, kind).json()
    session = sign(c, key, card, token).json()
    original = card["claimId"]
    url = BASE + "/" + original
    next_holder = "did:ccd:testnet:pkc:" + "ed" * 32
    bridge_state = "not_submitted"
    calls = []

    def bridge(operation, payload):
        if payload:
            calls.append((operation, payload["holderDid"]))
        if operation == original:
            return {"status": bridge_state} if bridge_state else None
        return {"status": "submitted", "holderDid": next_holder, "transactionHash": TX, "proof": {}, "randomness": {}}

    monkeypatch.setattr(s.transport, "bridge", bridge)
    old_callback = {**session, "holderDid": HOLDER}
    assert c.post(url + "/issue", headers=RENTER, json=old_callback).status_code == 503
    assert c.post(url + "/status", headers=RENTER, json=session).json()["status"] == "not_submitted"
    retry = {**session, "attemptId": original}
    assert c.post(url + "/retry", headers=OTHER, json=retry).status_code == 404
    bridge_state = None  # An ambiguous result must never unlock the holder.
    monkeypatch.setattr(s.transport, "retire", lambda _: False)
    assert c.post(url + "/status", headers=RENTER, json=session).json()["status"] == "issuing"
    assert c.post(url + "/retry", headers=RENTER, json=retry).status_code == 409
    assert c.post(url + "/issue", headers=RENTER, json={**session, "holderDid": next_holder}).status_code == 409
    bridge_state = "retired"  # The bridge committed retirement but its first response was lost.
    monkeypatch.setattr(s.transport, "retire", lambda operation: operation == original)
    assert c.post(url + "/status", headers=RENTER, json=session).json()["status"] == "not_submitted"
    rotated = c.post(url + "/retry", headers=RENTER, json=retry).json()
    assert rotated["status"] == "authorized" and rotated["attemptId"] != original
    assert c.post(url + "/retry", headers=RENTER, json=retry).json() == rotated
    assert c.post(url + "/issue", headers=RENTER, json=old_callback).status_code == 409
    callback = {**session, "attemptId": rotated["attemptId"], "holderDid": next_holder}
    assert c.post(url + "/issue", headers=RENTER, json=callback).status_code == 200
    assert c.post(url + "/retry", headers=RENTER, json={**session, "attemptId": rotated["attemptId"]}).status_code == 409
    assert calls == [(original, HOLDER), (original, HOLDER), (rotated["attemptId"], next_holder)]
    def missing_receipt(operation, payload):
        assert operation == rotated["attemptId"] and payload is None
        return {"status": "not_submitted"}
    monkeypatch.setattr(s.transport, "bridge", missing_receipt)
    assert c.post(url + "/issue", headers=RENTER, json=callback).status_code == 502


@pytest.mark.parametrize("kind,expected,subindex", [("income", 13235, 0), ("residence", 13234, 0),
                                                   ("income", 50000, 0), ("residence", 50001, 1)])
def test_wallet_delivery_restore_and_finality(system, monkeypatch, kind, expected, subindex):
    c,s,key = system
    if kind == "income":
        s.settings.zrent_wallet_income_registry_index = expected
    else:
        s.settings.zrent_residence_registry_index = expected
        s.settings.zrent_residence_registry_subindex = subindex
    def start_precheck(idempotency_key, expected_registry, renter=RENTER):
        created = c.post("/api/requests", headers={**renter, "Idempotency-Key": idempotency_key},
                         json={"action": "income_precheck", "target": {"roomId": "B02"}})
        assert created.status_code in (200, 201), created.text
        with s.db.read() as db:
            policy = db.execute("SELECT policy_snapshot_json FROM requests WHERE request_id=?",
                                (created.json()["requestId"],)).fetchone()[0]
        assert json.loads(policy)["registryIndex"] == expected_registry
        return created.json()["requestId"]

    if kind == "income":
        legacy_registry = s.settings.zrent_income_registry_index
        legacy_draft = start_precheck("before-wallet-credential", legacy_registry)
    if kind == "residence":
        assert prepare(c,kind=kind).status_code == 409
        intent = payment_intent(c,RENTER)
        with s.db.write_transaction() as db:
            db.execute("UPDATE payments SET status='confirmed',payer_address=? WHERE payment_id=?",(PAYER,intent["paymentId"]))
        assert prepare(c,kind=kind).status_code == 409
        assert c.post("/api/me/residency/issue",headers=RENTER,json={}).status_code == 200
        token = None
    else:
        token = invitation(c)
    prep = prepare(c,token,kind)
    assert prep.status_code == 200, prep.text
    card = prep.json()
    assert card["registry"] == {"index": str(expected), "subindex": str(subindex)}
    assert card["credential"]["issuer"] == f"did:ccd:testnet:sci:{expected}:{subindex}/issuer"
    session = sign(c,key,card,token).json()
    url = BASE+"/"+card["claimId"]
    issue = {**session,"holderDid":HOLDER}
    handoff = {"status":"submitted","transactionHash":TX,"holderDid":HOLDER,"proof":{"proofValue":"fixture"},
               "randomness":{"fixture":"never-persist"}}
    sent = []
    def bridge(operation,payload):
        assert operation == card["claimId"]
        if payload is not None:
            sent.append(payload)
            assert (payload["registryIndex"], payload["registrySubindex"], payload["kind"]) == (expected, subindex, kind)
            return None  # The submission succeeded but the original HTTP reply was lost.
        return handoff
    monkeypatch.setattr(s.transport,"bridge",bridge)
    monkeypatch.setattr(s.transport,"finality",lambda tx:{})
    assert c.post(url+"/issue",headers=OTHER,json=issue).status_code == 404
    assert c.post(url+"/issue",headers=RENTER,json={**issue,"claimSession":"z"*64}).status_code == 403
    assert c.post(url+"/issue",headers=RENTER,json=issue).status_code == 202
    assert c.post(url+"/issue",headers=RENTER,json={**issue,"holderDid":"did:ccd:testnet:pkc:"+"ef"*32}).status_code == 409
    pending = c.post(url+"/status",headers=RENTER,json=session).json()
    assert pending["status"] == "submitted" and not pending["walletSaved"] and "proof" not in pending
    delivered = c.post(url+"/issue",headers=RENTER,json=issue)
    assert delivered.status_code == 200 and delivered.json()["randomness"] == handoff["randomness"]
    assert delivered.headers["cache-control"] == "no-store" and len(sent) == 1
    with s.db.read() as db:
        row = db.execute("SELECT * FROM wallet_credential_claims WHERE claim_id=?",(card["claimId"],)).fetchone()
        assert "never-persist" not in str(tuple(row)) and session["claimSession"] not in row
    result = registration(row,KINDS[kind])
    if kind == "residence":
        with s.db.read() as db:
            sub = db.execute("SELECT * FROM credential_issuance_submissions WHERE transaction_hash=?",(TX,)).fetchone()
        s.tracker._apply_final_result(sub,result)
    else:
        monkeypatch.setattr(s.transport,"finality",lambda tx:{**result,"trace":[None]})
        assert c.post(url+"/status",headers=RENTER,json=session).json()["status"] == "submitted"
        monkeypatch.setattr(s.transport,"finality",lambda tx:result)
    before = c.post(url+"/status",headers=RENTER,json=session).json()
    assert before["status"] == "issued" and not before["walletSaved"]
    if kind == "income":
        start_precheck("before-wallet-save", legacy_registry)
    saved = c.post(url+"/saved",headers=RENTER,json=session).json()
    assert saved["walletSaved"] and saved["explorerUrl"].endswith(TX)
    if kind == "income":
        assert start_precheck("before-wallet-credential", legacy_registry) == legacy_draft
        start_precheck("after-wallet-save", expected)
        start_precheck("other-wallet-not-upgraded", legacy_registry, OTHER)
        with s.db.write_transaction() as db:
            db.execute("UPDATE wallet_credential_claims SET valid_until='2000-01-01T00:00:00.000Z'")
        start_precheck("expired-wallet-credential", legacy_registry)


def test_public_issuer_matches_first_precheck_for_independent_visitors(system):
    client, claims, _ = system
    cfg = claims.settings
    cfg.zrent_wallet_income_registry_index = 13363
    cfg.zrent_public_demo_income_daily_limit = 0
    def draft(user, key):
        return client.post("/api/requests", headers={**user, "Idempotency-Key": key},
                           json={"action": "income_precheck", "target": {"roomId": "C02-6A"}}).json()
    old = draft(RENTER, "pre-release")
    assert old["data"]["registryIndex"] == cfg.zrent_income_registry_index
    cfg.zrent_public_demo_income_daily_limit = 5
    for visitor in (RENTER, OTHER):
        new = draft(visitor, "new-visitor")
        assert new["data"]["registryIndex"] == new["data"]["claimRegistryIndex"] == 13363
        assert new["proofStatus"] != "verified"
        assert draft(visitor, "new-visitor")["requestId"] == new["requestId"]
        other = OTHER if visitor == RENTER else RENTER
        assert client.get("/api/requests/" + new["requestId"], headers=other).status_code == 404
        consent = client.post("/api/requests/" + new["requestId"] + "/consent",
                              headers={**visitor, "Idempotency-Key": "give-consent"},
                              json={"expectedVersion": new["version"]})
        assert consent.status_code in (200, 201), consent.text
        challenge = client.get("/api/requests/" + new["requestId"] + "/proof-request", headers=visitor).json()
        assert challenge["registryIndex"] == 13363
    assert draft(RENTER, "pre-release")["data"]["registryIndex"] == old["data"]["registryIndex"]
    cfg.zrent_issuer_bridge_token = None
    assert draft(OTHER, "disabled")["data"]["registryIndex"] == cfg.zrent_income_registry_index


def test_account_lookup_is_bound_to_the_prepared_claim(system, monkeypatch):
    client, claims, _ = system
    card = prepare(client, invitation(client)).json()
    path = f"{BASE}/{card['claimId']}/account-key"
    lookups = []
    def resolved(account):
        lookups.append(account)
        return "ba" * 32
    monkeypatch.setattr(claims.transport, "account_key", resolved)
    assert client.post(path, headers=OTHER, json={}).status_code == 404
    assert not lookups
    response = client.post(path, headers=RENTER, json={})
    assert response.json() == {"accountPublicKey": "ba" * 32}
    assert response.headers["cache-control"] == "no-store" and lookups == [PAYER]
    with claims.db.read() as conn:
        row = conn.execute("SELECT authorized_at FROM wallet_credential_claims WHERE claim_id=?", (card["claimId"],)).fetchone()
        assert row["authorized_at"] is None


def test_account_info_requires_a_single_matching_threshold_one_ed25519_key():
    from app.business.service import DomainError
    from app.issuer.claim_transport import simple_account_key
    from app.issuer.residence_status import _field
    address, key = account_bytes(PAYER), bytes(range(32))
    key_entry = _field(1, _field(2, _field(1, key)))
    def info(kind=1, threshold=1, entries=key_entry, index=0):
        keys = entries + _field(2, _field(1, 1))
        cred = _field(1, index) + _field(2, _field(kind, _field(1, keys)))
        return _field(4, cred) + _field(5, _field(1, threshold)) + _field(10, _field(1, address))
    for kind in (1, 2):
        assert simple_account_key(info(kind), address) == key.hex()
    with pytest.raises(ValueError):
        simple_account_key(info(), account_bytes(RECIPIENT))
    for bad in (info(threshold=2), info(index=1), info(entries=key_entry * 2)):
        with pytest.raises(DomainError) as error:
            simple_account_key(bad, address)
        assert error.value.code == "account_unsupported"
