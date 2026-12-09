"""Exercise the private issuer contract without contacting a wallet, node or registry."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from threading import Event

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
from fastapi.testclient import TestClient
import pytest

from bridge import ManagedIssuer, Registry, Store, checked_url, create_app


TOKEN = "fixture-bridge-authorization-for-local-tests"
AUTH = {"Authorization": "Bearer " + TOKEN}
SCHEMA = 'data:,{"type":"object","$ref":"#/$defs/credential"}'
META = "https://operator.example/credential.json"
REGISTRIES = {
    kind: Registry(index, 0, "http://127.0.0.1:" + str(port), SCHEMA, META, "cd" * 32)
    for kind, index, port in (("residence", 13234, 8101), ("income", 13235, 8102))
}


def body(kind):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return {"kind": kind, "registryIndex": REGISTRIES[kind].index, "registrySubindex": 0,
            "holderDid": "did:ccd:testnet:pkc:" + "ab" * 32,
            "validFrom": now.isoformat(), "validUntil": (now + timedelta(days=2)).isoformat(),
            **({"buildingId": "D03"} if kind == "residence" else {"monthlyIncome": 22500})}


def official_response(payload):
    attribute = next(iter(payload["credentialSubject"]["attributes"]))
    index, kind = (13234, "Residence") if attribute == "buildingId" else (13235, "SimulatedMonthlyIncome")
    did = f"did:ccd:testnet:sci:{index}:0"
    return {
        "txHash": sha256(b"local-response-only").hexdigest(),
        "credential": {
            "id": did + "/credentialEntry/" + "ab" * 32, "issuer": did + "/issuer/",
            "type": ["VerifiableCredential", "ConcordiumVerifiableCredential", kind],
            "credentialSchema": {"id": SCHEMA, "type": "JsonSchema2023"},
            "proof": {"type": "Ed25519Signature2020", "proofPurpose": "assertionMethod",
                      "verificationMethod": "did:ccd:testnet:pkc:" + "cd" * 32, "proofValue": "dd" * 64},
            "randomness": {attribute: "ee" * 32},
            "credentialSubject": payload["credentialSubject"], "validFrom": payload["validFrom"], "validUntil": payload["validUntil"],
        },
    }


@pytest.fixture
def config(tmp_path):
    return REGISTRIES, TOKEN, Store(tmp_path / "issued.db", Fernet(Fernet.generate_key()))


@pytest.mark.parametrize("kind", REGISTRIES)
def test_signed_reply_replays_after_restart_without_second_registration(config, kind):
    calls = []

    def upstream(req):
        assert req.url.path == "/v0/issue"
        assert req.url.port == (8101 if kind == "residence" else 8102)
        payload = json.loads(req.content)
        calls.append(payload)
        assert payload["metadataUrl"] == {"url": META}
        assert payload["holderRevocable"] is True
        return httpx.Response(200, json=official_response(payload))

    original = body(kind)
    url = "/v1/issuances/issuer-test-operation"
    for _ in range(2):
        with TestClient(create_app(config, httpx.MockTransport(upstream))) as api:
            assert api.get("/health").json()["enabledKinds"] == ["income", "residence"]
            result = api.post(url, json=original, headers=AUTH)
            assert result.status_code == 200
            assert result.json()["transactionHash"] == sha256(b"local-response-only").hexdigest()
            assert result.json()["randomness"] in ({"monthlyIncome": "ee" * 32}, {"buildingId": "ee" * 32})
            assert result.json() == api.get(url, headers=AUTH).json()
            assert result.headers["Cache-Control"] == "no-store"
            assert api.post(url, json={**original, "holderDid": "did:ccd:testnet:pkc:" + "45" * 32}, headers=AUTH).status_code == 409
            assert api.post(url + "-changed", json=original, headers=AUTH).status_code == 409
    assert len(calls) == 1
    assert b"e" * 64 not in config[2].path.read_bytes()


def test_concurrent_dispatch_goes_to_official_issuer_once(config):
    started, release = Event(), Event()
    registered = []

    def upstream(req):
        registered.append(req)
        started.set()
        assert release.wait(5)
        return httpx.Response(200, json=official_response(json.loads(req.content)))

    with TestClient(create_app(config, httpx.MockTransport(upstream))) as api, ThreadPoolExecutor(2) as pool:
        payload = body("income")
        url = "/v1/issuances/issue-concurrently"
        first = pool.submit(api.post, url, json=payload, headers=AUTH)
        assert started.wait(5)
        assert api.post(url + "/retire", headers=AUTH).status_code == 409
        assert api.post(url, json=payload, headers=AUTH).status_code == 202
        release.set()
        assert first.result().status_code == 200
        assert len(registered) == 1


@pytest.mark.parametrize("problem", ["write_timeout", "upstream500", "wrong_scope", "wrong_dates", "wrong_holder", "wrong_hash", "wrong_issuer"])
def test_uncertain_result_stays_closed_on_retry(config, problem):
    calls = []

    def upstream(req):
        calls.append(req)
        if problem == "write_timeout":
            raise httpx.WriteTimeout("upstream may have received request")
        if problem == "upstream500":
            return httpx.Response(500)
        raw = official_response(json.loads(req.content))
        if problem == "wrong_scope":
            raw["credential"]["credentialSubject"]["attributes"] = {"buildingId": "B01"}
        if problem == "wrong_dates":
            raw["credential"]["validUntil"] = raw["credential"]["validFrom"]
        if problem == "wrong_holder":
            raw["credential"]["id"] += "x"
        if problem == "wrong_hash":
            raw.pop("txHash")
        if problem == "wrong_issuer":
            raw["credential"]["proof"]["verificationMethod"] = "did:ccd:testnet:pkc:" + "77" * 32
        return httpx.Response(200, json=raw)

    with TestClient(create_app(config, httpx.MockTransport(upstream))) as api:
        url, data = "/v1/issuances/uncertain-operation", body("residence")
        for _ in range(2):
            res = api.post(url, json=data, headers=AUTH)
            assert res.status_code == 202
            assert res.json()["status"] == "reconciliation_required"
            assert api.post(url + "/retire", headers=AUTH).status_code == 409
            if problem in {"wrong_scope", "wrong_dates", "wrong_holder"}:
                assert res.json()["observedTransactionHash"] == sha256(b"local-response-only").hexdigest()
            assert "transactionHash" not in res.json() and "proof" not in res.json()
        assert len(calls) == 1


def test_unreachable_before_send_is_retriable(config):
    calls = []

    def upstream(req):
        calls.append(req)
        if len(calls) == 1:
            raise httpx.ConnectError("connect failed")
        return httpx.Response(200, json=official_response(json.loads(req.content)))

    with TestClient(create_app(config, httpx.MockTransport(upstream))) as api:
        url, data = "/v1/issuances/retry-connect", body("income")
        assert api.post(url, json=data, headers=AUTH).json() == {"status": "not_submitted"}
        assert api.post(url, json=data, headers=AUTH).status_code == 200
        assert len(calls) == 2


def test_retire_pre_send_failure_prevents_late_delivery_and_releases_unused_holder(config):
    calls = []

    def upstream(req):
        calls.append(req)
        if len(calls) == 1:
            raise httpx.ConnectTimeout("connection never established")
        return httpx.Response(200, json=official_response(json.loads(req.content)))

    original, replacement = "/v1/issuances/old-attempt", "/v1/issuances/new-attempt"
    payload = body("income")
    with TestClient(create_app(config, httpx.MockTransport(upstream))) as api:
        assert api.post(original + "/retire", headers=AUTH).status_code == 409
        assert api.post(original, json=payload, headers=AUTH).json() == {"status": "not_submitted"}
        assert api.post(original + "/retire").status_code == 403
        for _ in range(2):
            assert api.post(original + "/retire", headers=AUTH).json() == {"status": "retired"}
        assert api.post(original, json=payload, headers=AUTH).json() == {"status": "retired"}
        assert api.get(original, headers=AUTH).json() == {"status": "retired"}
        assert api.post(replacement, json=payload, headers=AUTH).json()["status"] == "submitted"
        assert api.post(replacement + "/retire", headers=AUTH).status_code == 409
        assert len(calls) == 2


def test_only_private_testnet_scoped_requests(config):
    def unexpected(_):
        raise AssertionError("Invalid request reached issuer.")

    with TestClient(create_app(config, httpx.MockTransport(unexpected))) as api:
        url = "/v1/issuances/no-unauthorized-issuance"
        assert api.get(url).status_code == api.post(url, json=body("income")).status_code == 403
        assert api.get(url, headers=AUTH).status_code == 404
        for change in ({"monthlyIncome": 999999}, {"buildingId": "B03"}, {"holderDid": "did:ccd:mainnet:pkc:" + "ab" * 32},
                       {"credentialSubject": {"attributes": {"monthlyIncome": 50000}}}, {"validUntil": "2000-01-01T00:00:00Z"}):
            assert api.post(url, json={**body("income"), **change}, headers=AUTH).status_code == 422
        assert api.post(url, json={**body("income"), "registryIndex": 13234}, headers=AUTH).status_code == 409
        assert api.post(url, json={**body("residence"), "buildingId": "E04"}, headers=AUTH).status_code == 422
        assert checked_url(SCHEMA) == SCHEMA
        with pytest.raises(ValueError):
            checked_url("data:text/html,<html/>")
        with pytest.raises(ValueError):
            checked_url("https://user:pw@invalid.example/")
        with pytest.raises(ValueError):
            checked_url(SCHEMA, private=True)


def test_operator_environment_sets_only_selected_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("ZRENT_ISSUER_BRIDGE_TOKEN", TOKEN)
    monkeypatch.setenv("ZRENT_ISSUER_BRIDGE_DB", str(tmp_path / "issuer.db"))
    monkeypatch.setenv("ZRENT_ISSUER_BRIDGE_RECOVERY_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("ZRENT_INCOME_ISSUER_URL", raising=False)
    for key, value in {"ISSUER_URL": "http://127.0.0.1:8101", "REGISTRY_INDEX": "13234",
                       "SCHEMA_URL": SCHEMA, "METADATA_URL": META, "ISSUER_PUBLIC_KEY": "cd" * 32}.items():
        monkeypatch.setenv("ZRENT_RESIDENCE_" + key, value)
    with TestClient(create_app(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=official_response(json.loads(r.content)))))) as api:
        assert api.get("/health").json() == {"ok": True, "enabledKinds": ["residence"]}
        assert api.post("/v1/issuances/configured-test", headers=AUTH, json=body("residence")).status_code == 200
        assert api.post("/v1/issuances/income-test", headers=AUTH, json=body("income")).status_code == 503


def test_managed_issuer_restarts_per_registry_on_the_shared_test_account(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    source = tmp_path / "fixture-binary"
    source.write_bytes(b"fixture")
    monkeypatch.setenv("ZRENT_ISSUER_BINARY_PATH", str(source))
    monkeypatch.setenv("ZRENT_TESTNET_ISSUER_WALLET_JSON", '{"address":"fixture"}')
    registries = {}
    for kind, base in REGISTRIES.items():
        key = Ed25519PrivateKey.generate()
        public = key.public_key().public_bytes_raw().hex()
        monkeypatch.setenv(f"ZRENT_{kind.upper()}_ISSUER_KEY_JSON",
                           json.dumps({"signKey": key.private_bytes_raw().hex(), "verifyKey": public}))
        registries[kind] = Registry(base.index, 0, base.endpoint, base.schema, base.metadata, public)

    subprocess_events = []
    class Process:
        def __init__(self, _argv, *, env, **_options):
            assert env["CONCORDIUM_WEB3ID_NETWORK"] == "testnet"
            assert "ZRENT_TESTNET_ISSUER_WALLET_JSON" not in env
            self.registry = env["CONCORDIUM_WEB3ID_ISSUER_REGISTRY_ADDRESS"]
            self.running = True
            subprocess_events.append(("start", self.registry))

        def poll(self):
            return None if self.running else 0

        def terminate(self):
            self.running = False
            subprocess_events.append(("stop", self.registry))

        def wait(self, *, timeout=None):
            return 0

    monkeypatch.setattr("bridge.subprocess.Popen", Process)
    worker = ManagedIssuer(work, registries)
    def local_listener(request):
        return httpx.Response(200 if request.method == "POST" else 404)
    with httpx.Client(transport=httpx.MockTransport(local_listener)) as local:
        for kind, registry in registries.items():
            assert worker.submit(registry, {}, local).status_code == 200
    assert subprocess_events == [("start", "<13234,0>"), ("stop", "<13234,0>"),
                                 ("start", "<13235,0>"), ("stop", "<13235,0>")]
