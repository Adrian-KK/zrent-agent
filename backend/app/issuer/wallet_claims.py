"""Bind each testnet issuance to a signed renter wallet before the private issuer can spend CCD."""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from app.issuer.configuration import wallet_issuer_configured

from app.business.contracts import TrackResidenceIssuanceBody
from app.business.service import DomainError
from app.explorer import testnet_transaction_url
from app.issuer.claim_transport import ClaimTransport, account_bytes
from app.issuer.residence_registration import finalized_registration


KINDS = {"income": "SimulatedMonthlyIncome", "residence": "Residence"}
DEMO_USD = 22500
HOLDER = re.compile(r"did:ccd:testnet:pkc:([0-9a-fA-F]{64})")


def now():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def denied():
    return DomainError(403, "credential_claim_denied", "This wallet is not authorized for this credential claim.")


class WalletClaims:
    def __init__(self, service, tracker):
        self.service = service
        self.settings = service.settings
        self.db = service.db
        self.tracker = tracker
        self.transport = ClaimTransport(self.settings)

    def enabled(self, kind):
        return (kind == "income" or self.tracker.enabled) and wallet_issuer_configured(self.settings, kind)

    def registry(self, kind):
        if kind == "income":
            return self.settings.zrent_wallet_income_registry_index, 0
        return self.settings.zrent_residence_registry_index, self.settings.zrent_residence_registry_subindex

    def income_scope(self):
        index = self.settings.zrent_wallet_income_registry_index
        return "income" if index == 13235 else f"income:{index}"

    def require_enabled(self, kind):
        if not self.enabled(kind):
            raise DomainError(503, "wallet_issuer_unavailable", "The testnet issuer is not configured for this credential.")

    def residence(self, conn, uid, wallet):
        instant = now().isoformat()
        row = conn.execute("""
            SELECT l.ends_at, l.room_id, l.holder_ref, i.issue_id, i.status,
                   EXISTS(SELECT 1 FROM payments p WHERE p.user_id=l.user_id AND p.lease_id=l.lease_id
                          AND p.status='confirmed' AND p.payer_address=?) AS is_payer
            FROM leases l JOIN occupancies o USING(lease_id) JOIN credential_issues i USING(occupancy_id)
            WHERE l.user_id=? AND l.property_id=? AND l.status='active' AND l.starts_at<=? AND l.ends_at>?
              AND o.confirmed_at IS NOT NULL AND o.revoked_at IS NULL AND i.holder_ref=l.holder_ref
              AND EXISTS(SELECT 1 FROM payments p WHERE p.user_id=l.user_id AND p.lease_id=l.lease_id AND p.status='confirmed')
              AND i.status IN ('pending_issuance','issued')
            ORDER BY l.starts_at DESC, o.occupancy_id DESC LIMIT 1
        """, (wallet, uid, self.service.catalog.community["id"], instant, instant)).fetchone()
        if row is None:
            raise DomainError(409, "paid_occupancy_required", "Complete the rent payment and confirm move-in for this lease first.")
        return row

    def invite(self, uid, wallet, kind):
        self.require_enabled(kind)
        account_bytes(wallet)
        token = secrets.token_urlsafe(32)
        expiry = stamp(now() + timedelta(hours=1))
        with self.db.write_transaction() as conn:
            scope = self.residence(conn, uid, wallet)["issue_id"] if kind == "residence" else self.income_scope()
            conn.execute("INSERT INTO wallet_credential_invitations VALUES (?,?,?,?,?,?,NULL)",
                         (hashlib.sha256(token.encode()).hexdigest(), uid, wallet, kind, scope, expiry))
        return {"invitationToken": token, "kind": kind, "expiresAt": expiry}

    def invitation(self, conn, uid, wallet, scope, token, claim_id=None):
        if not token:
            return None
        row = conn.execute("""
            SELECT token_digest FROM wallet_credential_invitations WHERE token_digest=? AND user_id=?
              AND wallet_account=? AND scope=? AND ((used_claim_id IS NULL AND expires_at>?) OR used_claim_id=?)
        """, (hashlib.sha256(token.encode()).hexdigest(), uid, wallet, scope, stamp(now()), claim_id)).fetchone()
        if not row:
            raise denied()
        return row["token_digest"]

    def _mac(self, label, data):
        key = self.settings.zrent_issuer_bridge_token.get_secret_value().encode()
        return hmac.new(key, ("zrent-wallet:" + label + ":" + data).encode(), hashlib.sha256).hexdigest()

    def challenge(self, row, slot):
        cid = row["claim_id"]
        return (f"ZRent Testnet | Authorize {row['kind']} credential delivery\n"
                f"Wallet: {row['wallet_account']}\nClaim: {cid}\nExpires: {stamp(datetime.fromtimestamp((slot+2)*300, timezone.utc))}\n"
                f"Nonce: {self._mac('challenge', cid+':'+str(slot))}")

    def prepare(self, uid, kind, wallet, token):
        self.require_enabled(kind)
        account_bytes(wallet)
        instant = now()
        registry, subindex = self.registry(kind)
        with self.db.write_transaction() as conn:
            residence = self.residence(conn, uid, wallet) if kind == "residence" else None
            scope = residence["issue_id"] if residence else self.income_scope()
            row = conn.execute("SELECT * FROM wallet_credential_claims WHERE user_id=? AND wallet_account=? AND scope=?",
                               (uid, wallet, scope)).fetchone()
            if row:
                self.verify_current_registry(row)
            invitation = self.invitation(conn, uid, wallet, scope, token, row["claim_id"] if row else None)
            if not (row and row["authorized_at"]):
                if not invitation and ((residence and not residence["is_payer"])
                                       or (not residence and self.settings.zrent_public_demo_income_daily_limit == 0)):
                    raise DomainError(403, "invitation_required", "Use the one-time invitation for your testnet wallet.")
            if not row:
                if residence and residence["status"] != "pending_issuance":
                    raise DomainError(409, "credential_already_issued", "This occupancy already has a credential.")
                # Discard abandoned unsigned requests; signed or submitted operations retain their stable identifiers.
                conn.execute("DELETE FROM wallet_credential_claims WHERE authorized_at IS NULL AND created_at < ?",
                             (stamp(instant - timedelta(days=1)),))
                room = self.service.catalog.get_room(residence["room_id"]) if residence else None
                if residence and (not room or not room.get("buildingId")):
                    raise denied()
                until = instant + timedelta(days=30)
                if residence:
                    until = min(until, datetime.fromisoformat(residence["ends_at"]))
                row = conn.execute("""
                    INSERT INTO wallet_credential_claims
                        (claim_id,user_id,wallet_account,kind,scope,registry_index,registry_subindex,issue_id,building_id,
                         created_at,valid_from,valid_until,invitation_required) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *
                """, ("wc_" + secrets.token_hex(16), uid, wallet, kind, scope, registry,
                      subindex, residence["issue_id"] if residence else None, room["buildingId"] if room else None,
                      stamp(instant), stamp(instant), stamp(until), int(bool(invitation)))).fetchone()
        attrs = {"buildingId": row["building_id"]} if residence else {"monthlyIncome": DEMO_USD}
        credential = {"$schema": "https://json-schema.org/draft/2020-12/schema",
                      "type": ["VerifiableCredential", "ConcordiumVerifiableCredential", KINDS[kind]],
                      "issuer": f"did:ccd:testnet:sci:{registry}:{subindex}/issuer", "issuanceDate": row["valid_from"],
                      "credentialSubject": {"attributes": attrs},
                      "credentialSchema": {"id": getattr(self.settings, "zrent_"+kind+"_schema_url"), "type": KINDS[kind]}}
        slot = int(instant.timestamp()) // 300
        return {"claimId": row["claim_id"], "kind": kind, "walletAccount": wallet, "challenge": self.challenge(row, slot),
                "registry": {"index": str(registry), "subindex": str(subindex)},
                "stage": self.summary(row)["status"], "credential": credential,
                "metadataUrl": getattr(self.settings, "zrent_"+kind+"_metadata_url"),
                "expiresAt": stamp(datetime.fromtimestamp((slot+2)*300, timezone.utc))}

    def owned(self, conn, uid, cid, session=None):
        row = conn.execute("SELECT * FROM wallet_credential_claims WHERE user_id=? AND claim_id=?", (uid,cid)).fetchone()
        if not row:
            raise DomainError(404, "credential_claim_not_found", "The credential claim could not be found.")
        self.require_enabled(row["kind"])
        if row["valid_until"] <= stamp(now()):
            raise DomainError(410, "credential_claim_expired", "The validity period for this claim has ended.")
        if session is not None and (not row["authorized_at"] or not secrets.compare_digest(session, self._mac("session", cid))):
            raise denied()
        return row

    def verify_current_registry(self, row):
        if self.registry(row["kind"]) != (row["registry_index"], row["registry_subindex"]):
            raise DomainError(409, "issuer_registry_changed", "The original claim belongs to a different issuer registry.")

    def account_key(self, uid, cid):
        with self.db.read() as conn:
            row = self.owned(conn, uid, cid)
            self.verify_current_registry(row)
        return {"accountPublicKey": self.transport.account_key(row["wallet_account"])}

    def authorize(self, uid, cid, challenge, key, signature, token):
        with self.db.read() as conn:
            row = self.owned(conn, uid, cid)
            self.verify_current_registry(row)
        slot = int(now().timestamp()) // 300
        if not any(secrets.compare_digest(challenge.encode(), self.challenge(row, i).encode()) for i in (slot, slot-1)):
            raise DomainError(403, "wallet_challenge_expired", "Reopen this claim to sign a fresh challenge.")
        self.transport.verify_wallet(row["wallet_account"], challenge, key, signature)
        with self.db.write_transaction() as conn:
            row = self.owned(conn, uid, cid)
            self.verify_current_registry(row)
            if not row["authorized_at"]:
                invite = self.invitation(conn, uid, row["wallet_account"], row["scope"], token)
                if row["invitation_required"] and not invite:
                    raise denied()
                if row["issue_id"]:
                    residence = self.residence(conn, uid, row["wallet_account"])
                    if (residence["issue_id"] != row["issue_id"] or residence["status"] != "pending_issuance"
                            or not (residence["is_payer"] or invite)):
                        raise denied()
                elif not invite:
                    limit = self.settings.zrent_public_demo_income_daily_limit
                    total = conn.execute("""SELECT count(*) FROM wallet_credential_claims WHERE kind='income'
                        AND invitation_required=0 AND substr(authorized_at,1,10)=?""", (stamp(now())[:10],)).fetchone()[0]
                    if not limit or total >= limit:
                        raise DomainError(429, "demo_income_limit", "The daily allowance for demo income credentials has been reached.")
                try:
                    conn.execute("UPDATE wallet_credential_claims SET authorized_at=?, invitation_required=? WHERE claim_id=?",
                                 (stamp(now()), int(bool(invite)), cid))
                except sqlite3.IntegrityError:
                    raise DomainError(409, "credential_already_claimed", "This wallet or occupancy already has an authorized claim.")
                if invite:
                    conn.execute("UPDATE wallet_credential_invitations SET used_claim_id=? WHERE token_digest=?", (cid, invite))
        return {"claimSession": self._mac("session", cid)}

    def summary(self, row):
        status = ("rejected" if row["rejected_at"] else "issued" if row["registration_verified_at"] else
                  "submitted" if row["transaction_hash"] else "issuing" if row["holder_key_hash"] else
                  "authorized" if row["authorized_at"] else "prepared")
        return {"status": status, "walletSaved": bool(row["wallet_saved_at"]), "attemptId": self.operation(row),
                "transactionHash": row["transaction_hash"], "explorerUrl": testnet_transaction_url(row["transaction_hash"])}

    @staticmethod
    def operation(row):
        return row["bridge_operation_id"] or row["claim_id"]

    def retry(self, uid, cid, session, attempt):
        with self.db.read() as conn:
            row = self.owned(conn, uid, cid, session)
            self.verify_current_registry(row)
            if self.operation(row) != attempt:
                return self.summary(row)
            if not row["holder_key_hash"] or row["transaction_hash"]:
                raise DomainError(409, "issuance_retry_unavailable", "Check the current registration before retrying.")
        # The bridge must prevent all future sends on this attempt, including already queued callbacks.
        if not self.transport.retire(attempt):
            raise DomainError(409, "issuance_retry_unavailable", "The issuer could not confirm a safe retry.")
        with self.db.write_transaction() as conn:
            row = self.owned(conn, uid, cid, session)
            self.verify_current_registry(row)
            if self.operation(row) != attempt:
                return self.summary(row)
            if row["transaction_hash"]:
                raise DomainError(409, "issuance_conflict", "This claim already has a registration transaction.")
            if row["issue_id"]:
                released = conn.execute("""DELETE FROM credential_issuance_dispatches
                    WHERE issue_id=? AND operation_id=? AND signed_holder_key_hash=? AND signed_commitment_digest IS NULL
                    AND NOT EXISTS (SELECT 1 FROM credential_issuance_submissions WHERE issue_id=? AND status='pending')""",
                    (row["issue_id"], attempt, row["holder_key_hash"], row["issue_id"])).rowcount
                if not released:
                    raise DomainError(409, "issuance_conflict", "This occupancy has a different issuance in progress.")
            conn.execute("UPDATE wallet_credential_claims SET bridge_operation_id=?, holder_key_hash=NULL WHERE claim_id=?",
                         ("wc_" + secrets.token_hex(16), cid))
            return self.summary(self.owned(conn, uid, cid, session))

    def _bind_holder(self, conn, uid, row, digest):
        if row["holder_key_hash"] and row["holder_key_hash"] != digest:
            raise DomainError(409, "wallet_holder_changed", "This claim is bound to the original wallet credential key.")
        if row["issue_id"]:
            residence = self.residence(conn, uid, row["wallet_account"])
            if residence["issue_id"] != row["issue_id"]:
                raise denied()
            if not row["holder_key_hash"]:
                dispatch = conn.execute("SELECT * FROM credential_issuance_dispatches WHERE issue_id=?",
                                        (row["issue_id"],)).fetchone()
                pending = conn.execute("""SELECT 1 FROM credential_issuance_submissions
                    WHERE issue_id=? AND status='pending'""", (row["issue_id"],)).fetchone()
                if (residence["status"] != "pending_issuance" or pending or
                        (dispatch and (dispatch["signed_commitment_digest"] or datetime.fromisoformat(dispatch["expires_at"]) > now()))):
                    raise DomainError(409, "issuance_conflict", "Another issuance operation already holds this occupancy.")
                conn.execute("""INSERT INTO credential_issuance_dispatches
                    (issue_id,operation_id,expires_at,signed_holder_key_hash) VALUES(?,?,?,?)
                    ON CONFLICT(issue_id) DO UPDATE SET operation_id=excluded.operation_id, expires_at=excluded.expires_at,
                        signed_holder_key_hash=excluded.signed_holder_key_hash, signed_commitment_digest=NULL""",
                             (row["issue_id"], self.operation(row), (now()+timedelta(minutes=10)).isoformat(), digest))
        if not row["holder_key_hash"]:
            conn.execute("UPDATE wallet_credential_claims SET holder_key_hash=? WHERE claim_id=?", (digest,row["claim_id"]))

    def _record_submission(self, row, body):
        if not body:
            return False
        holder = HOLDER.fullmatch(str(body.get("holderDid", "")))
        tx = body.get("transactionHash")
        if (not holder or hashlib.sha256(bytes.fromhex(holder[1])).hexdigest() != row["holder_key_hash"]
                or not isinstance(tx, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", tx)
                or (row["transaction_hash"] is not None and row["transaction_hash"] != tx.lower())):
            raise DomainError(502, "issuer_receipt_mismatch", "The issuer response does not match this operation.")
        if row["issue_id"]:
            with self.db.read() as conn:
                res = self.residence(conn, row["user_id"], row["wallet_account"])
                if res["issue_id"] != row["issue_id"]:
                    raise denied()
            self.tracker.submit(row["issue_id"], TrackResidenceIssuanceBody(
                transactionHash=tx, holderRef=res["holder_ref"], credentialPublicKey=holder[1], operationId=self.operation(row)))
        try:
            with self.db.write_transaction() as conn:
                changed = conn.execute("""UPDATE wallet_credential_claims SET transaction_hash=? WHERE claim_id=?
                    AND coalesce(bridge_operation_id,claim_id)=? AND holder_key_hash=?
                    AND (transaction_hash IS NULL OR transaction_hash=?)""",
                    (tx.lower(),row["claim_id"],self.operation(row),row["holder_key_hash"],tx.lower())).rowcount
                if not changed:
                    raise DomainError(409, "issuance_conflict", "This claim has another registration transaction.")
        except sqlite3.IntegrityError:
            raise DomainError(409, "issuance_conflict", "This registration transaction is already linked to a claim.")
        return True

    def issue(self, uid, cid, session, holder_did, attempt=None):
        holder = HOLDER.fullmatch(holder_did)
        if not holder:
            raise DomainError(422, "invalid_holder_did", "Select a Concordium testnet credential holder.")
        digest = hashlib.sha256(bytes.fromhex(holder[1])).hexdigest()
        with self.db.write_transaction() as conn:
            row = self.owned(conn, uid, cid, session)
            self.verify_current_registry(row)
            operation = self.operation(row)
            if (attempt or cid) != operation:
                raise DomainError(409, "issuance_attempt_changed", "This wallet prompt belongs to an earlier attempt.")
            if row["rejected_at"]:
                raise DomainError(409, "registration_rejected", "The original registration was rejected.")
            self._bind_holder(conn, uid, row, digest)
            row = self.owned(conn, uid, cid, session)
        payload = {"holderDid": holder_did, "kind": row["kind"], "registryIndex": row["registry_index"],
                   "registrySubindex": row["registry_subindex"], "validFrom": row["valid_from"], "validUntil": row["valid_until"]}
        if row["issue_id"]:
            payload["buildingId"] = row["building_id"]
        else:
            payload["monthlyIncome"] = DEMO_USD
        body = self.transport.bridge(operation, None if row["transaction_hash"] else payload)
        if not row["transaction_hash"] and body and body.get("status") == "not_submitted":
            # A definite pre-send failure can be retried while the original wallet callback is still open.
            body = self.transport.bridge(operation, payload)
        if body and body.get("status") in {"not_submitted", "retired"}:
            if row["transaction_hash"]:
                raise DomainError(502, "issuer_delivery_unavailable", "The issuer could not recover the original wallet delivery.")
            raise DomainError(503, "issuer_not_submitted", "The issuer did not submit this registration.")
        if not self._record_submission(row, body):
            return 202, {"status": "reconciliation_required"}
        if not isinstance(body.get("proof"), dict) or not isinstance(body.get("randomness"), dict):
            raise DomainError(502, "issuer_delivery_unavailable", "The original wallet delivery is incomplete.")
        return 200, {"status": "submitted", "transactionHash": body["transactionHash"].lower(),
                     "proof": body["proof"], "randomness": body["randomness"]}

    def status(self, uid, cid, session, *, saved=False):
        with self.db.read() as conn:
            row = self.owned(conn, uid, cid, session)
        before_send = False
        if row["holder_key_hash"] and not row["transaction_hash"]:
            existing = self.transport.bridge(self.operation(row), None)
            before_send = bool(existing and existing.get("status") in {"not_submitted", "retired"})
            if not before_send:
                self._record_submission(row, existing)
        checked_operation = self.operation(row)
        with self.db.write_transaction() as conn:
            row = self.owned(conn, uid, cid, session)
            if saved:
                if not row["transaction_hash"] or row["rejected_at"]:
                    raise DomainError(409, "credential_not_delivered", "The issuer has not returned a wallet delivery.")
                conn.execute("""UPDATE wallet_credential_claims SET wallet_saved_at=coalesce(wallet_saved_at,?)
                    WHERE claim_id=?""", (stamp(now()),cid))
        if row["transaction_hash"] and not (row["registration_verified_at"] or row["rejected_at"]):
            self._refresh_finality(row)
        with self.db.read() as conn:
            result = self.summary(self.owned(conn, uid, cid, session))
            if before_send and result["status"] == "issuing" and result["attemptId"] == checked_operation:
                result["status"] = "not_submitted"
            return result

    def _refresh_finality(self, row):
        tx = row["transaction_hash"]
        verified, rejected = False, False
        if row["issue_id"]:
            # The existing Residence tracker checks the registry, holder, event and expiry.
            with self.db.read() as conn:
                record = conn.execute("""SELECT status,registration_verified_at FROM credential_issuance_submissions
                    WHERE issue_id=? AND transaction_hash=? AND holder_key_hash=?""",
                                      (row["issue_id"],tx,row["holder_key_hash"])).fetchone()
                verified = bool(record and record["status"] == "issued" and record["registration_verified_at"])
                rejected = bool(record and record["status"] == "rejected")
        else:
            result = self.transport.finality(tx)
            if result.get("transactionHash") != tx or result.get("status") != "finalized":
                return
            rejected = result.get("outcome") == "reject"
            try:
                trace = result.get("trace")
                if not rejected and (result.get("outcome") != "success" or not isinstance(trace, list)
                                     or not all(isinstance(update, dict) for update in trace)):
                    return
                record = finalized_registration(result, tx, row["registry_index"], row["registry_subindex"],
                                                row["holder_key_hash"], KINDS["income"])
                verified = bool(record and stamp(record[1]) == row["valid_until"])
                rejected = not verified
            except (KeyError, TypeError, AttributeError, ValueError, OverflowError, OSError):
                return
        if verified or rejected:
            with self.db.write_transaction() as conn:
                conn.execute("""UPDATE wallet_credential_claims SET registration_verified_at=?, rejected_at=?
                    WHERE claim_id=? AND transaction_hash=? AND registration_verified_at IS NULL AND rejected_at IS NULL""",
                             (stamp(now()) if verified else None, stamp(now()) if rejected else None, row["claim_id"],tx))
