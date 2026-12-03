"""HTTP contract, privacy and launch-gate acceptance checks."""

import json

import pytest
from fastapi.testclient import TestClient

from acceptance.run_facilities import case_counts, contract_versions, suites_passed
from app.business.facility_contracts import FACILITY_CONTRACT_VERSION
from app.config import STAGE_ONE_CONTRACT_VERSION, Settings
from app.main import create_app
from test_facilities_d2 import query
from test_facilities_d3 import count, env, make_draft, proof_request, read_request, submit, wallet
from test_facilities_d4 import CANCEL, RESCHEDULE, change, details
from test_facilities_f2 import PASSKEY_OPTIONS, access, entry, poll, ready
from test_parking_reviews import OTHER, RENTER


FACILITIES = "2026-12-03.facilities.v1"
STAGE_ONE = "2026-11-28.s1"


def test_acceptance_evidence_uses_the_deployed_contract_defaults():
    assert contract_versions() == {
        "facilities": FACILITY_CONTRACT_VERSION,
        "stageOne": STAGE_ONE_CONTRACT_VERSION,
    } == {"facilities": FACILITIES, "stageOne": STAGE_ONE}


def test_versioned_facility_lifecycle_preserves_stage_one_contract(env):
    catalog = env.client.get("/api/facilities", headers=RENTER)
    assert catalog.status_code == 200 and catalog.json()["contractVersion"] == FACILITIES
    candidates = query(env, headers=RENTER)
    assert candidates.status_code == 200 and candidates.json()["contractVersion"] == FACILITIES
    assert candidates.headers["Cache-Control"] == "no-store"

    request_id = make_draft(env)
    assert read_request(env, request_id)["contractVersion"] == FACILITIES
    consent = env.client.post(
        f"/api/requests/{request_id}/consent", headers={**RENTER, "Idempotency-Key": "consent-f3"},
        json={"expectedVersion": 1},
    )
    assert consent.status_code == 200 and consent.json()["contractVersion"] == FACILITIES
    proof = proof_request(env, request_id)
    response = submit(env, request_id, wallet(env, proof))
    assert response.status_code == 200
    confirmed = response.json()
    assert confirmed["contractVersion"] == FACILITIES
    assert (confirmed["proofStatus"], confirmed["businessStatus"], confirmed["calendarSyncStatus"]) == (
        "verified", "confirmed", "pending",
    )
    booking_id = confirmed["data"]["bookingId"]
    assert details(env, booking_id).json()["contractVersion"] == FACILITIES

    for action, extra in ((CANCEL, {}), (RESCHEDULE, {"slotOfferId": candidates.json()["items"][-1]["slotOfferId"]})):
        draft = change(env, action, booking_id, action, extra=extra)
        assert draft.status_code == 201 and draft.json()["contractVersion"] == FACILITIES

    baseline = env.client.post(
        "/api/requests", headers={**OTHER, "Idempotency-Key": "income-f3"},
        json={"action": "income_precheck", "target": {"roomId": "B02"}},
    )
    assert baseline.status_code == 201 and baseline.json()["contractVersion"] == STAGE_ONE
    assert env.client.get("/health").json()["contractVersion"] == STAGE_ONE


@pytest.mark.parametrize("route,body", [
    ("/api/requests", {"action": "facility_booking", "target": {}}),
    ("/api/requests", {"action": "facility_cancel", "target": {}}),
    ("/api/requests", {"action": "facility_reschedule", "target": {}}),
    ("/api/requests/example/consent", {"expectedVersion": 1}),
    ("/api/requests/example/presentation", {"outcome": "proof_not_obtained"}),
])
def test_unknown_wallet_and_facility_fields_are_omitted_from_validation_response(env, route, body, caplog):
    private_key = "untrusted-credential-id-as-object-key"
    private_value = "untrusted-proof-as-object-value"
    response = env.client.post(
        route, json={**body, private_key: private_value}, headers={**RENTER, "Idempotency-Key": "f3-invalid"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_input"
    assert private_key not in response.text + caplog.text
    assert private_value not in response.text + caplog.text
    assert count(env, "facility_bookings") == 0 and env.verifier.calls == 0


def test_terminal_public_shape_omits_restricted_protocol_material(ready):
    response = entry(ready)
    assert response.status_code == 200
    result = poll(ready.access, ready.parent)
    assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
    assert set(result.json()) == {"ok", "facilityId", "startAt", "endAt", "result"}
    assert result.json()["result"] == "allowed"
    assert poll(ready.access, ready.parent, name="b").status_code == 404


def test_unqualified_deployment_defaults_keep_facilities_and_writes_disabled(tmp_path, monkeypatch):
    for name in ("ZRENT_ENABLE_FACILITIES", "ZRENT_ENABLE_SITE_ACCESS", "ZRENT_FACILITY_SYNC_WORKER",
                 "ZRENT_CALENDAR_WRITE_TRANSPORT"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, zrent_db_path=str(tmp_path / "gates.sqlite"))
    assert settings.zrent_enable_facilities is False and settings.zrent_enable_site_access is False
    assert settings.zrent_facility_sync_worker is False and settings.zrent_calendar_write_transport == "mock"
    with TestClient(create_app(settings=settings)) as client:
        health = client.get("/health").json()
        assert (health["facilitiesEnabled"], health["siteAccessEnabled"]) == (False, False)
        for method, path in (("GET", "/api/facilities"), ("POST", PASSKEY_OPTIONS)):
            response = client.request(method, path, headers=RENTER)
            assert response.status_code == 422 and response.json()["error"]["code"] == "unsupported_action"


def test_public_case_counts_omit_junit_details_even_on_failure(tmp_path):
    report = tmp_path / "sample.xml"
    secret = "SYNTHETIC_PRIVATE_ASSERTION_OR_LOCATOR"
    report.write_text(
        f'<testsuites><testsuite><testcase classname="tests.test_facilities_f3" name="{secret}">'
        f'<failure message="{secret}">{secret}</failure></testcase>'
        '<testcase classname="tests.test_facilities_f2"><skipped /></testcase>'
        '<testcase classname="tests.test_payments" /></testsuite></testsuites>',
        encoding="utf-8",
    )
    counts = case_counts(report)
    assert counts == {
        "a_c_and_payments": {"total": 1, "passed": 1},
        "d_f_prior_to_f3": {"total": 1, "passed": 0},
        "f3": {"total": 1, "passed": 0},
    }
    assert secret not in json.dumps(counts)
    assert not suites_passed(counts, 0)
