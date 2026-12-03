"""Online facility entry with WebAuthn, current Residence and atomic settlement."""

import json
import uuid
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest
from sqlite3 import Row

from webauthn import (
    generate_authentication_options, generate_registration_options, options_to_json,
    verify_authentication_response, verify_registration_response,
)
from webauthn.helpers import (
    base64url_to_bytes, bytes_to_base64url, decode_credential_public_key,
    decoded_public_key_to_cryptography, generate_challenge, generate_user_handle,
    parse_cbor, parse_client_data_json,
)
from webauthn.helpers.cose import COSEAlgorithmIdentifier, COSECRV
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor, UserVerificationRequirement,
)

from app.audit.logger import write_audit_event
from app.business.contracts import NextAction
from app.business.facility_access_config import AccessDeployment
from app.business.facility_slots import SlotQueryError, SlotQueryLimiter
from app.business.facility_time import new_york_text, utc_text
from app.business.service import DomainError, ZRentService
from app.issuer.residence_status import FRESH_SECONDS


REGISTRATION_TTL = timedelta(seconds=120)
TERMINAL_TTL = timedelta(seconds=60)
ES256 = [COSEAlgorithmIdentifier.ECDSA_SHA_256]
UV_REQUIRED = UserVerificationRequirement.REQUIRED
ACCESS_ERRORS = {
    "not_found_or_not_owned": (404, "Access resource not found.", NextAction.none),
    "stale_version": (409, "The booking or terminal has changed.", NextAction.refresh_request),
    "idempotency_conflict": (409, "Idempotency-Key already used for different inputs.", NextAction.refresh_request),
    "challenge_already_consumed": (409, "This challenge has already been used.", NextAction.refresh_request),
    "passkey_already_registered": (409, "This passkey is already registered.", NextAction.none),
    "entry_already_used": (409, "This booking has already been used for entry.", NextAction.none),
    "entry_window_closed": (409, "Entry is outside the booking window.", NextAction.none),
    "entry_challenge_expired": (410, "Get a fresh challenge.", NextAction.none),
    "entry_verification_failed": (422, "WebAuthn verification failed.", NextAction.none),
    "passkey_required": (422, "Register a passkey before entry.", NextAction.none),
    "residence_required": (422, "An active, verified Residence is required.", NextAction.none),
    "registry_unavailable": (503, "Current Residence status is unavailable.", NextAction.wait_service),
}


def _error(code: str) -> DomainError:
    status, message, next_action = ACCESS_ERRORS[code]
    return DomainError(status, code, message, retryable=status == 503, next_action=next_action)


def _id(prefix: str) -> str:
    return prefix + "_" + uuid.uuid4().hex


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _future(row: Row, now: datetime) -> None:
    if now >= datetime.fromisoformat(row["expires_at"]):
        raise _error("entry_challenge_expired")


def _unused(row: Row, now: datetime) -> None:
    if row["consumed_at"] is not None:
        raise _error("challenge_already_consumed")
    _future(row, now)


def _result(state: str, facility: str, event: Row | None = None) -> dict:
    return {
        "ok": True, "result": state, "facilityId": facility,
        "startAt": new_york_text(datetime.fromisoformat(event["start_utc"])) if event is not None else None,
        "endAt": new_york_text(datetime.fromisoformat(event["end_utc"])) if event is not None else None,
    }


def audit_access(conn, actor: str, action: str, outcome: str, stamp: str, *, booking: Row | None = None) -> None:
    metadata = {"action": action}
    if outcome not in {"registered", "allowed"}:
        metadata["errorCode"] = outcome
    if booking is not None:
        metadata.update(facilityId=booking["facility_id"], bookingVersion=booking["version"])
    write_audit_event(
        conn, trace_id=_id("trc"), actor_type=actor, outcome=outcome, created_at=stamp,
        event_type="access.registration_result" if action.startswith("passkey_") else "access.entry_result",
        metadata=metadata,
    )


class FacilityAccess:
    def __init__(self, zrent: ZRentService) -> None:
        self.zrent = zrent
        self.db = zrent.db
        self.clock = zrent.facility_clock
        self.deployment = AccessDeployment.load(zrent.settings)
        if self.deployment is not None:
            self.deployment.install_terminals(self.db)
        self.limits = {
            "query": SlotQueryLimiter(),
            "terminal": SlotQueryLimiter(),
            "submit": SlotQueryLimiter(10),
        }

    @property
    def enabled(self) -> bool:
        cfg = self.zrent.settings
        return cfg.zrent_enable_facilities and cfg.zrent_enable_site_access and self.deployment is not None

    def limit(self, group: str, principal: str) -> None:
        try:
            self.limits[group].check(principal, self.clock())
        except SlotQueryError as exc:
            raise DomainError(
                429, "rate_limited", "Too many access requests. Try again later.", retryable=True,
                headers={"Retry-After": str(exc.retry_after)},
            ) from None

    def _derive(self, version: str, domain: str, data) -> bytes:
        key = self.deployment.keys.get(version)
        if key is None:
            raise _error("entry_challenge_expired")
        return digest(key, _canonical([domain, data]), "sha256")

    def _operation(self, conn, caller, action, key, payload):
        row = conn.execute("""
            SELECT resource_id, payload_hash FROM operations
            WHERE principal = ? AND action = ? AND operation_id = ?
        """, (caller.principal, action, key)).fetchone()
        if row is not None:
            version, _, saved = row["payload_hash"].partition(":")
            if not compare_digest(saved, self._derive(version, f"operation/{action}", payload).hex()):
                raise _error("idempotency_conflict")
            return row["resource_id"]
        return None

    def _commit_operation(self, conn, caller, action, operation_key, payload, target, stamp) -> None:
        version = self.deployment.key_version
        fingerprint = self._derive(version, f"operation/{action}", payload).hex()
        conn.execute("""
            INSERT INTO operations (principal, action, operation_id, payload_hash, resource_kind,
                                    resource_id, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'committed', ?, ?)
        """, (caller.principal, action, operation_key, f"{version}:{fingerprint}", action, target, stamp, stamp))

    @staticmethod
    def _account(conn, user_id: str, rp_id: str) -> Row | None:
        return conn.execute(
            "SELECT * FROM facility_passkey_accounts WHERE user_id = ? AND rp_id = ?", (user_id, rp_id),
        ).fetchone()

    @staticmethod
    def _passkeys(conn, user_id: str, rp_id: str, *, snapshot: str | None = None) -> list[Row]:
        return conn.execute("""
            SELECT * FROM facility_passkeys WHERE user_id = ? AND rp_id = ?
              AND ((? IS NULL AND revoked_at IS NULL) OR passkey_id IN (SELECT value FROM json_each(?)))
            ORDER BY passkey_id
        """, (user_id, rp_id, snapshot, snapshot)).fetchall()

    @staticmethod
    def _descriptors(passkeys: list[Row]) -> list[PublicKeyCredentialDescriptor]:
        return [PublicKeyCredentialDescriptor(id=key["webauthn_credential_id"]) for key in passkeys]

    def _check_rp(self, row: Row) -> None:
        if row["rp_id"] != self.deployment.rp_id or row["origin"] != self.deployment.origin:
            raise _error("entry_verification_failed")

    def _registration(self, conn, registration_id: str, user_id: str) -> Row:
        row = conn.execute("""
            SELECT c.*, a.user_handle FROM facility_passkey_registration_challenges c
            JOIN facility_passkey_accounts a USING (user_id, rp_id)
            WHERE c.registration_id = ? AND c.user_id = ?
        """, (registration_id, user_id)).fetchone()
        if row is None:
            raise _error("not_found_or_not_owned")
        self._check_rp(row)
        return row

    def passkey_options(self, caller, key: str) -> tuple[int, dict]:
        rp_id, origin = self.deployment.rp_id, self.deployment.origin
        with self.db.write_transaction() as conn:
            now = self.clock()
            registration_id = self._operation(conn, caller, "passkey_options", key, {})
            status = 200
            if registration_id is None:
                if self._account(conn, caller.user_id, rp_id) is None:
                    conn.execute("INSERT INTO facility_passkey_accounts VALUES (?, ?, ?)",
                                 (caller.user_id, rp_id, generate_user_handle()[:32]))
                registration_id, stamp = _id("reg"), utc_text(now)
                excluded = [p["passkey_id"] for p in self._passkeys(conn, caller.user_id, rp_id)]
                conn.execute("""
                    INSERT INTO facility_passkey_registration_challenges
                        (registration_id, user_id, rp_id, origin, challenge, excluded_passkey_ids_json,
                         created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (registration_id, caller.user_id, rp_id, origin, bytes_to_base64url(generate_challenge()[:32]),
                      json.dumps(excluded), stamp, utc_text(now + REGISTRATION_TTL)))
                self._commit_operation(conn, caller, "passkey_options", key, {}, registration_id, stamp)
                status = 201
            row = self._registration(conn, registration_id, caller.user_id)
            _future(row, now)
            excluded = self._passkeys(conn, caller.user_id, rp_id, snapshot=row["excluded_passkey_ids_json"])
        options = generate_registration_options(
            rp_id=rp_id, rp_name="ZRent", user_id=row["user_handle"], user_name="resident",
            user_display_name="ZRent resident", challenge=base64url_to_bytes(row["challenge"]),
            timeout=120000, supported_pub_key_algs=ES256,
            authenticator_selection=AuthenticatorSelectionCriteria(user_verification=UV_REQUIRED),
            exclude_credentials=self._descriptors(excluded),
        )
        return status, {"ok": True, "registrationId": registration_id,
                        "expiresAt": new_york_text(datetime.fromisoformat(row["expires_at"])),
                        "publicKey": json.loads(options_to_json(options))}

    def register(self, caller, key: str, body) -> tuple[int, dict]:
        payload = body.model_dump(mode="json", exclude_none=True)
        action = "passkey_register"
        with self.db.read() as conn:
            row = self._registration(conn, body.registrationId, caller.user_id)
            previous = self._operation(conn, caller, action, key, payload)
            if previous is not None:
                return 200, {"ok": True, "passkeyId": previous, "registered": True}
            _unused(row, self.clock())
        try:
            credential = payload["credential"]
            response = body.credential.response
            if parse_client_data_json(base64url_to_bytes(response.clientDataJSON)).cross_origin:
                raise ValueError
            attestation = parse_cbor(base64url_to_bytes(response.attestationObject))
            if attestation["fmt"] != "none" or attestation["attStmt"] != {}:
                raise ValueError
            verified = verify_registration_response(
                credential=credential, expected_challenge=base64url_to_bytes(row["challenge"]),
                expected_rp_id=row["rp_id"], expected_origin=row["origin"],
                require_user_presence=True, require_user_verification=True, supported_pub_key_algs=ES256,
            )
            public_key = decode_credential_public_key(verified.credential_public_key)
            if public_key.crv != COSECRV.P256 or verified.credential_id != base64url_to_bytes(body.credential.rawId):
                raise ValueError
            decoded_public_key_to_cryptography(public_key)
        except Exception:
            # Library errors can contain attacker-supplied values and credential data.
            raise _error("entry_verification_failed") from None

        with self.db.write_transaction() as conn:
            current = self._registration(conn, body.registrationId, caller.user_id)
            previous = self._operation(conn, caller, action, key, payload)
            if previous is not None:
                return 200, {"ok": True, "passkeyId": previous, "registered": True}
            now = self.clock()
            _unused(current, now)
            if current != row:
                raise _error("entry_verification_failed")
            if conn.execute("""
                SELECT 1 FROM facility_passkeys WHERE rp_id = ? AND webauthn_credential_id = ?
            """, (row["rp_id"], verified.credential_id)).fetchone():
                raise _error("passkey_already_registered")
            passkey_id, stamp = _id("pk"), utc_text(now)
            self._consume(conn, "registration", current, stamp)
            conn.execute("""
                INSERT INTO facility_passkeys (passkey_id, user_id, rp_id, webauthn_credential_id,
                                               cose_public_key, sign_count, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (passkey_id, caller.user_id, row["rp_id"], verified.credential_id,
                  verified.credential_public_key, verified.sign_count, stamp))
            self._commit_operation(conn, caller, action, key, payload, passkey_id, stamp)
            audit_access(conn, "renter", action, "registered", stamp)
        return 201, {"ok": True, "passkeyId": passkey_id, "registered": True}

    @staticmethod
    def _terminal(conn, terminal_id: str) -> Row | None:
        return conn.execute("""
            SELECT t.*, f.enabled AS facility_enabled FROM facility_access_terminals t
            JOIN facilities f USING (facility_id) WHERE terminal_id = ?
        """, (terminal_id,)).fetchone()

    @staticmethod
    def _parent(conn, challenge_id: str, terminal_id: str | None = None) -> Row:
        row = conn.execute("""
            SELECT * FROM facility_terminal_challenges WHERE terminal_challenge_id = ?
              AND (? IS NULL OR terminal_id = ?)
        """, (challenge_id, terminal_id, terminal_id)).fetchone()
        if row is None:
            raise _error("not_found_or_not_owned")
        return row

    def _nonce(self, parent) -> bytes:
        return self._derive(parent["nonce_key_version"], "terminal-nonce", [
            parent["terminal_challenge_id"], parent["terminal_id"], parent["term_version"],
            parent["facility_id"], parent["expires_at"],
        ])

    @staticmethod
    def _check_nonce(parent: Row, nonce: bytes) -> None:
        if not compare_digest(sha256(nonce).hexdigest(), parent["nonce_digest"]):
            raise _error("not_found_or_not_owned")

    def terminal_challenge(self, caller, key: str) -> tuple[int, dict]:
        action = "terminal_challenge"
        with self.db.write_transaction() as conn:
            term = self._terminal(conn, caller.terminal_id)
            if (
                term is None or not term["enabled"] or not term["facility_enabled"]
                or (term["facility_id"], term["version"]) != (caller.facility_id, caller.version)
            ):
                raise _error("not_found_or_not_owned")
            now = self.clock()
            previous = self._operation(conn, caller, action, key, {})
            if previous is not None:
                parent = self._parent(conn, previous, caller.terminal_id)
                _future(parent, now)
                if (term["facility_id"], term["version"]) != (parent["facility_id"], parent["term_version"]):
                    raise _error("entry_challenge_expired")
                nonce = self._nonce(parent)
                self._check_nonce(parent, nonce)
            else:
                parent = {
                    "terminal_challenge_id": _id("tc"), "terminal_id": caller.terminal_id,
                    "facility_id": term["facility_id"], "term_version": term["version"],
                    "nonce_key_version": self.deployment.key_version,
                    "created_at": utc_text(now), "expires_at": utc_text(now + TERMINAL_TTL),
                }
                nonce = self._nonce(parent)
                conn.execute("""
                    INSERT INTO facility_terminal_challenges
                        (terminal_challenge_id, terminal_id, facility_id, term_version, nonce_key_version,
                         created_at, expires_at, nonce_digest)
                    VALUES (:terminal_challenge_id, :terminal_id, :facility_id, :term_version, :nonce_key_version,
                            :created_at, :expires_at, :nonce_digest)
                """, {**parent, "nonce_digest": sha256(nonce).hexdigest()})
                self._commit_operation(conn, caller, action, key, {}, parent["terminal_challenge_id"], parent["created_at"])
        return (200 if previous else 201), {
            "ok": True, "terminalChallengeId": parent["terminal_challenge_id"], "facilityId": parent["facility_id"],
            "scanPayload": {"terminalChallengeId": parent["terminal_challenge_id"], "nonce": bytes_to_base64url(nonce)},
            "expiresAt": new_york_text(datetime.fromisoformat(parent["expires_at"])),
        }

    def _check_terminal_binding(self, terminal: Row | None, parent: Row) -> None:
        configured = self.deployment.terminals.get(parent["terminal_id"])
        if (
            terminal is None or not terminal["enabled"] or not terminal["facility_enabled"]
            or terminal["facility_id"] != parent["facility_id"] or terminal["version"] != parent["term_version"]
            or configured is None or not configured.enabled
            or configured.facilityId.value != parent["facility_id"] or configured.version != parent["term_version"]
        ):
            raise _error("stale_version")

    def _booking(self, conn, booking_id: str, user_id: str) -> Row:
        row = conn.execute("""
            SELECT b.*, f.enabled AS facility_enabled FROM facility_bookings b
            JOIN facilities f USING (facility_id) WHERE b.booking_id = ? AND b.user_id = ?
        """, (booking_id, user_id)).fetchone()
        if row is None:
            raise _error("not_found_or_not_owned")
        return row

    @staticmethod
    def _window(booking: Row, version: int, now: datetime) -> None:
        if booking["status"] != "confirmed" or booking["version"] != version or not booking["facility_enabled"]:
            raise _error("stale_version")
        start, end = (datetime.fromisoformat(booking[k]) for k in ("start_utc", "end_utc"))
        if not start - timedelta(minutes=10) <= now < end:
            raise _error("entry_window_closed")

    @staticmethod
    def _new_entry(conn, booking: Row) -> None:
        if conn.execute("SELECT 1 FROM facility_entry_events WHERE booking_id = ?",
                        (booking["booking_id"],)).fetchone():
            raise _error("entry_already_used")

    def _residence(self, conn, booking: Row, now: datetime):
        user_id, booking_id = booking["user_id"], booking["booking_id"]
        try:
            issue = self.zrent._booking_residence(conn, booking_id, user_id, now)
            associated = issue is not None and self.zrent._has_residence_association(conn, issue, user_id)
        except Exception:
            raise _error("registry_unavailable") from None
        if not associated:
            raise _error("residence_required")
        return issue

    def _read_status(self, issue):
        try:
            return self.zrent.residence_status.read(issue, now=self.clock())
        except Exception:
            raise _error("registry_unavailable") from None

    @staticmethod
    def _current_status(status, now: datetime) -> None:
        if status.status == "unknown" or (status.status == "active" and status.source != "chain") or (
            status.source == "chain" and (
                not status.is_current() or not timedelta(0) <= now - status.queried_at <= timedelta(seconds=FRESH_SECONDS)
            )
        ):
            raise _error("registry_unavailable")
        if status.status != "active":
            raise _error("residence_required")

    @staticmethod
    def _check_issue(child: Row, issue) -> None:
        if (child["issue_id"], child["occupancy_id"], child["occupancy_version"]) != (
            issue.issue_id, issue.occupancy_id, issue.occupancy_version,
        ):
            raise _error("residence_required")

    def _child(self, conn, child_id: str, booking_id: str, user_id: str) -> Row:
        row = conn.execute("""
            SELECT * FROM facility_entry_challenges
            WHERE entry_challenge_id = ? AND booking_id = ? AND user_id = ?
        """, (child_id, booking_id, user_id)).fetchone()
        if row is None:
            raise _error("not_found_or_not_owned")
        self._check_rp(row)
        return row

    def _derived_challenge(self, child, parent: Row) -> bytes:
        nonce = self._nonce(parent)
        self._check_nonce(parent, nonce)
        return self._derive(child["challenge_key_version"], "entry-challenge", [
            child["entry_challenge_id"], parent["terminal_challenge_id"], bytes_to_base64url(nonce),
            parent["terminal_id"], parent["term_version"], parent["facility_id"],
            child["user_id"], child["booking_id"], child["booking_version"], child["expires_at"],
            child["rp_id"], child["origin"],
        ])

    def _checked_parent(self, conn, parent_id: str, booking: Row) -> Row:
        parent = self._parent(conn, parent_id)
        if parent["facility_id"] != booking["facility_id"]:
            raise _error("not_found_or_not_owned")
        self._check_terminal_binding(self._terminal(conn, parent["terminal_id"]), parent)
        return parent

    def _options_context(self, conn, booking, body, now):
        parent = self._checked_parent(conn, body.terminalChallengeId, booking)
        self._check_nonce(parent, base64url_to_bytes(body.nonce))
        self._window(booking, body.expectedVersion, now)
        _unused(parent, now)
        self._new_entry(conn, booking)
        rp_id = self.deployment.rp_id
        passkeys = self._passkeys(conn, booking["user_id"], rp_id)
        if not passkeys or self._account(conn, booking["user_id"], rp_id) is None:
            raise _error("passkey_required")
        return parent, passkeys, self._residence(conn, booking, now)

    def _authentication_options(self, conn, child: Row, parent: Row, now: datetime) -> dict:
        _future(child, now)
        challenge = self._derived_challenge(child, parent)
        if not compare_digest(sha256(challenge).hexdigest(), child["challenge_digest"]):
            raise _error("entry_verification_failed")
        passkeys = self._passkeys(conn, child["user_id"], child["rp_id"], snapshot=child["passkey_ids_json"])
        expires = datetime.fromisoformat(child["expires_at"])
        timeout = (expires - datetime.fromisoformat(child["created_at"])) // timedelta(milliseconds=1)
        options = generate_authentication_options(
            rp_id=child["rp_id"], challenge=challenge, timeout=timeout,
            allow_credentials=self._descriptors(passkeys), user_verification=UV_REQUIRED,
        )
        return {"ok": True, "entryChallengeId": child["entry_challenge_id"], "expiresAt": new_york_text(expires),
                "publicKey": json.loads(options_to_json(options))}

    def entry_options(self, caller, booking_id: str, key: str, body) -> tuple[int, dict]:
        action = "entry_options"
        payload = {"bookingId": booking_id, **body.model_dump(mode="json")}
        with self.db.read() as conn:
            conn.execute("BEGIN")
            booking = self._booking(conn, booking_id, caller.user_id)
            now = self.clock()
            previous = self._operation(conn, caller, action, key, payload)
            if previous is not None:
                child = self._child(conn, previous, booking_id, caller.user_id)
                parent = self._checked_parent(conn, child["terminal_challenge_id"], booking)
                return 200, self._authentication_options(conn, child, parent, now)
            _, _, issue = self._options_context(conn, booking, body, now)
        status = self._read_status(issue)
        with self.db.write_transaction() as conn:
            booking = self._booking(conn, booking_id, caller.user_id)
            now = self.clock()
            previous = self._operation(conn, caller, action, key, payload)
            if previous is not None:
                child = self._child(conn, previous, booking_id, caller.user_id)
                parent = self._checked_parent(conn, child["terminal_challenge_id"], booking)
                return 200, self._authentication_options(conn, child, parent, now)
            parent, passkeys, current_issue = self._options_context(conn, booking, body, now)
            if current_issue != issue:
                raise _error("residence_required")
            self._current_status(status, now)
            child = {
                "entry_challenge_id": _id("ec"), "terminal_challenge_id": parent["terminal_challenge_id"],
                "user_id": caller.user_id, "booking_id": booking_id, "booking_version": booking["version"],
                "rp_id": self.deployment.rp_id, "origin": self.deployment.origin,
                "passkey_ids_json": json.dumps([p["passkey_id"] for p in passkeys]),
                "issue_id": issue.issue_id, "occupancy_id": issue.occupancy_id, "occupancy_version": issue.occupancy_version,
                "challenge_key_version": self.deployment.key_version, "created_at": utc_text(now),
                "expires_at": min(parent["expires_at"], booking["end_utc"]),
            }
            challenge = self._derived_challenge(child, parent)
            conn.execute("""
                INSERT INTO facility_entry_challenges
                    (entry_challenge_id, terminal_challenge_id, booking_id, booking_version, user_id, rp_id, origin,
                     passkey_ids_json, issue_id, occupancy_id, occupancy_version, challenge_key_version,
                     challenge_digest, created_at, expires_at)
                VALUES (:entry_challenge_id, :terminal_challenge_id, :booking_id, :booking_version, :user_id, :rp_id,
                        :origin, :passkey_ids_json, :issue_id, :occupancy_id, :occupancy_version, :challenge_key_version,
                        :challenge_digest, :created_at, :expires_at)
            """, {**child, "challenge_digest": sha256(challenge).hexdigest()})
            row = self._child(conn, child["entry_challenge_id"], booking_id, caller.user_id)
            self._commit_operation(conn, caller, action, key, payload, row["entry_challenge_id"], utc_text(now))
            return 201, self._authentication_options(conn, row, parent, now)

    def _entry_context(self, conn, booking, body, now):
        child = self._child(conn, body.entryChallengeId, booking["booking_id"], booking["user_id"])
        parent = self._checked_parent(conn, child["terminal_challenge_id"], booking)
        self._window(booking, child["booking_version"], now)
        _unused(parent, now)
        _unused(child, now)
        self._new_entry(conn, booking)
        issue = self._residence(conn, booking, now)
        self._check_issue(child, issue)
        if child["invalidated_at"] is not None:
            raise _error("stale_version")
        credential_id = base64url_to_bytes(body.assertion.rawId)
        passkey = conn.execute("""
            SELECT p.*, a.user_handle FROM facility_passkeys p JOIN facility_passkey_accounts a USING (user_id, rp_id)
            WHERE p.user_id = ? AND p.rp_id = ? AND p.revoked_at IS NULL AND p.webauthn_credential_id = ?
              AND p.passkey_id IN (SELECT value FROM json_each(?))
        """, (booking["user_id"], child["rp_id"], credential_id, child["passkey_ids_json"])).fetchone()
        if passkey is None:
            raise _error("entry_verification_failed")
        return child, parent, passkey, issue

    def _verify_assertion(self, body, child: Row, parent: Row, passkey: Row) -> int:
        challenge = self._derived_challenge(child, parent)
        try:
            response = body.assertion.response
            if (
                not compare_digest(sha256(challenge).hexdigest(), child["challenge_digest"])
                or (response.userHandle is not None and not compare_digest(
                    base64url_to_bytes(response.userHandle), passkey["user_handle"],
                ))
                or parse_client_data_json(base64url_to_bytes(response.clientDataJSON)).cross_origin
            ):
                raise ValueError
            verified = verify_authentication_response(
                credential=body.assertion.model_dump(mode="json", exclude_none=True), expected_challenge=challenge,
                expected_rp_id=child["rp_id"], expected_origin=child["origin"],
                credential_public_key=passkey["cose_public_key"], credential_current_sign_count=passkey["sign_count"],
                require_user_verification=True,
            )
            return verified.new_sign_count
        except Exception:
            raise _error("entry_verification_failed") from None

    @staticmethod
    def _consume(conn, kind: str, row: Row, stamp: str) -> None:
        table, ident = {
            "registration": ("facility_passkey_registration_challenges", "registration_id"),
            "terminal": ("facility_terminal_challenges", "terminal_challenge_id"),
            "entry": ("facility_entry_challenges", "entry_challenge_id"),
        }[kind]
        active = " AND invalidated_at IS NULL" if kind == "entry" else ""
        updated = conn.execute(f"""
            UPDATE {table} SET consumed_at = ? WHERE {ident} = ? AND consumed_at IS NULL AND expires_at > ? {active}
        """, (stamp, row[ident], stamp))
        if updated.rowcount != 1:
            raise _error("challenge_already_consumed")

    @staticmethod
    def _event_replay(conn, event_id: str, booking: Row) -> dict:
        event = conn.execute("""
            SELECT * FROM facility_entry_events WHERE entry_event_id = ? AND booking_id = ?
        """, (event_id, booking["booking_id"])).fetchone()
        if event is None:
            raise _error("not_found_or_not_owned")
        return _result("allowed", event["facility_id"], event)

    def entry(self, caller, booking_id: str, key: str, body) -> dict:
        action = "entry"
        payload = {"bookingId": booking_id, **body.model_dump(mode="json", exclude_none=True)}
        with self.db.read() as conn:
            conn.execute("BEGIN")
            booking = self._booking(conn, booking_id, caller.user_id)
            previous = self._operation(conn, caller, action, key, payload)
            if previous is not None:
                return self._event_replay(conn, previous, booking)
            child, parent, passkey, issue = self._entry_context(conn, booking, body, self.clock())
        new_count = self._verify_assertion(body, child, parent, passkey)
        status = self._read_status(issue)
        with self.db.write_transaction() as conn:
            booking = self._booking(conn, booking_id, caller.user_id)
            previous = self._operation(conn, caller, action, key, payload)
            if previous is not None:
                return self._event_replay(conn, previous, booking)
            now = self.clock()
            current_child, current_parent, current_passkey, current_issue = self._entry_context(conn, booking, body, now)
            if current_issue != issue:
                raise _error("residence_required")
            if current_child != child or current_parent != parent or any(
                current_passkey[column] != passkey[column]
                for column in ("passkey_id", "cose_public_key", "sign_count", "user_handle")
            ):
                raise _error("entry_verification_failed")
            self._current_status(status, now)
            stamp, event_id = utc_text(now), _id("entry")
            self._consume(conn, "terminal", parent, stamp)
            self._consume(conn, "entry", child, stamp)
            conn.execute("""
                INSERT INTO facility_entry_events (entry_event_id, terminal_challenge_id, entry_challenge_id,
                    booking_id, booking_version, facility_id, start_utc, end_utc, decided_at, outcome)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'allowed')
            """, (event_id, parent["terminal_challenge_id"], child["entry_challenge_id"], booking_id, booking["version"],
                  booking["facility_id"], booking["start_utc"], booking["end_utc"], stamp))
            updated = conn.execute("""
                UPDATE facility_passkeys SET sign_count = ?, last_used_at = ?
                WHERE passkey_id = ? AND sign_count = ? AND revoked_at IS NULL
            """, (new_count, stamp, passkey["passkey_id"], passkey["sign_count"]))
            if updated.rowcount != 1:
                raise _error("entry_verification_failed")
            self._commit_operation(conn, caller, action, key, payload, event_id, stamp)
            audit_access(conn, "renter", action, "allowed", stamp, booking=booking)
            self._current_status(status, self.clock())
        return _result("allowed", booking["facility_id"], booking)

    def _result_context(self, conn, caller, parent: Row, event: Row, now: datetime):
        _future(parent, now)
        self._check_terminal_binding(self._terminal(conn, caller.terminal_id), parent)
        if (caller.facility_id, caller.version) != (parent["facility_id"], parent["term_version"]):
            raise _error("stale_version")
        child = conn.execute("SELECT * FROM facility_entry_challenges WHERE entry_challenge_id = ?",
                             (event["entry_challenge_id"],)).fetchone()
        booking = self._booking(conn, event["booking_id"], child["user_id"])
        self._window(booking, event["booking_version"], now)
        if booking["facility_id"] != parent["facility_id"]:
            raise _error("not_found_or_not_owned")
        issue = self._residence(conn, booking, now)
        self._check_issue(child, issue)
        return issue

    def terminal_result(self, caller, challenge_id: str) -> dict:
        with self.db.read() as conn:
            conn.execute("BEGIN")
            parent = self._parent(conn, challenge_id, caller.terminal_id)
            if parent["facility_id"] != caller.facility_id:
                raise _error("not_found_or_not_owned")
            event = conn.execute("SELECT * FROM facility_entry_events WHERE terminal_challenge_id = ?",
                                 (challenge_id,)).fetchone()
            facility, now = parent["facility_id"], self.clock()
            if event is None:
                state = "pending" if now < datetime.fromisoformat(parent["expires_at"]) else "expired"
                return _result(state, facility)
            try:
                issue = self._result_context(conn, caller, parent, event, now)
            except DomainError:
                return _result("denied", facility)
        try:
            status = self._read_status(issue)
            with self.db.read() as conn:
                conn.execute("BEGIN")
                now = self.clock()
                current = self._result_context(conn, caller, parent, event, now)
                self._current_status(status, now)
                if current == issue:
                    return _result("allowed", facility, event)
        except DomainError:
            pass
        return _result("denied", facility)
