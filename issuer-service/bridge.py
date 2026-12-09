"""Private, testnet-only adapter for the official Concordium web3id-issuer."""

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from time import monotonic, sleep
from typing import Literal
from urllib.parse import unquote_to_bytes, urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt


KINDS = {"residence": ("Residence", "buildingId"), "income": ("SimulatedMonthlyIncome", "monthlyIncome")}
HEX64 = re.compile(r"[a-fA-F0-9]{64}")
OPERATION = re.compile(r"[A-Za-z0-9_-]{8,128}")
HOLDER = re.compile(r"did:ccd:testnet:pkc:[0-9a-f]{64}")


@dataclass(frozen=True)
class Registry:
    index: int
    subindex: int
    endpoint: str
    schema: str
    metadata: str
    public_key: str | None = None


def checked_url(value: str, private: bool = False) -> str:
    # The pilot registries publish their schema inline. These values are operator configuration only.
    if not private and value.startswith(("data:,", "data:application/json,")) and len(value) <= 32768:
        if not isinstance(json.loads(unquote_to_bytes(value.split(",", 1)[1])), dict):
            raise ValueError("An inline registry resource must contain a JSON object.")
        return value
    parsed = urlsplit(value)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or (parsed.scheme != "https" and not (
                private and parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
            ))):
        raise ValueError("Use HTTPS URLs or an official issuer on HTTP loopback.")
    return value


def settings():
    registries = {}
    for kind in KINDS:
        prefix = "ZRENT_" + kind.upper()
        base = os.environ.get(prefix + "_ISSUER_URL")
        if not base:
            continue
        index_value = os.getenv("ZRENT_WALLET_INCOME_REGISTRY_INDEX") if kind == "income" else None
        index = int(index_value if index_value is not None else os.environ[prefix + "_REGISTRY_INDEX"])
        subindex = int(os.environ.get(prefix + "_REGISTRY_SUBINDEX", "0"))
        if not (0 <= index < 2**63 and 0 <= subindex < 2**63):
            raise ValueError("Invalid issuer registry address.")
        public_key = os.environ.get(prefix + "_ISSUER_PUBLIC_KEY")
        if public_key and not HEX64.fullmatch(public_key):
            raise ValueError("Invalid expected issuer public key.")
        registry = Registry(index, subindex, checked_url(base, private=True).rstrip("/"),
                            checked_url(os.environ[prefix + "_SCHEMA_URL"]), checked_url(os.environ[prefix + "_METADATA_URL"]),
                            public_key.lower() if public_key else None)
        if any((other.index, other.subindex) == (index, subindex) or other.endpoint == registry.endpoint
               for other in registries.values()):
            raise ValueError("Income and Residence need separate official issuers and registries.")
        registries[kind] = registry
    token = os.environ["ZRENT_ISSUER_BRIDGE_TOKEN"]
    if len(token) < 32 or token.strip().lower().startswith("@microsoft.keyvault("):
        raise ValueError("A private bridge token of at least 32 characters is required.")
    return registries, token, Store(Path(os.environ["ZRENT_ISSUER_BRIDGE_DB"]),
                                    Fernet(os.environ["ZRENT_ISSUER_BRIDGE_RECOVERY_KEY"].encode("ascii")))


class ManagedIssuer:
    """One official process at a time when both registries use the same account."""

    def __init__(self, workdir, registries):
        binary = Path(os.environ["ZRENT_ISSUER_BINARY_PATH"])
        self.executable = workdir / "web3id-issuer"
        shutil.copyfile(binary, self.executable)
        self.executable.chmod(0o700)
        self.lock = Lock()
        wallet = workdir / "wallet.json"
        self._private_json(wallet, os.environ["ZRENT_TESTNET_ISSUER_WALLET_JSON"])
        self.states = {}
        for kind, registry in registries.items():
            url = urlsplit(registry.endpoint)
            if url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port or url.path:
                raise ValueError("Managed issuers must listen on separate loopback ports.")
            key = workdir / f"{kind}-key.json"
            key_json = os.environ[f"ZRENT_{kind.upper()}_ISSUER_KEY_JSON"]
            pair = json.loads(key_json)
            derived = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(pair["signKey"]))
            verify_key = derived.public_key().public_bytes_raw().hex()
            if verify_key != registry.public_key or verify_key != pair["verifyKey"]:
                raise ValueError("Issuer signing key does not match configured public key.")
            self._private_json(key, key_json)
            prefix = "CONCORDIUM_WEB3ID_ISSUER_"
            self.states[registry.index, registry.subindex] = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(workdir),
                **{name: os.environ[name] for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "LD_LIBRARY_PATH")
                   if os.environ.get(name)},
                "TOKIO_WORKER_THREADS": "2",
                "RAYON_NUM_THREADS": "2",
                "CONCORDIUM_WEB3ID_NETWORK": "testnet",
                prefix + "NODE": "https://grpc.testnet.concordium.com:20000",
                prefix + "API_LISTEN_ADDRESS": f"127.0.0.1:{url.port}",
                prefix + "REGISTRY_ADDRESS": f"<{registry.index},{registry.subindex}>",
                prefix + "WALLET": str(wallet),
                prefix + "KEY": str(key),
            }

    @staticmethod
    def _private_json(path, data):
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
            out.write(data)

    @staticmethod
    def _read_startup_hint(output, hint):
        # Only a fixed classification can leave this reader. Rust errors can contain account data.
        markers = (
            ("shared_library", (b"error while loading shared libraries", b"version `glibc_")),
            ("thread_limit", (b"failed to spawn thread", b"can't spawn worker thread", b"resource temporarily unavailable")),
            ("listener_in_use", (b"address already in use",)),
            ("tls", (b"invalid peer certificate", b"unknownissuer", b"certificate verify failed")),
            ("node_connection", (b"connection refused", b"dns error", b"network is unreachable", b"transport error")),
            ("registry", (b"failed to query contract", b"contract does not exist")),
            ("wallet_file", (b"failed to read wallet", b"failed to load wallet")),
            ("issuer_key", (b"failed to read issuer key", b"failed to load issuer key")),
            ("arguments", (b"unexpected argument", b"required arguments were not provided", b"invalid value for")),
        )
        tail = b""
        with output:
            while chunk := output.read1(4096):
                if not hint:
                    data = tail + chunk.lower()
                    for category, phrases in markers:
                        if any(phrase in data for phrase in phrases):
                            hint.append(category)
                            break
                    tail = data[-64:]

    def submit(self, registry, payload, client):
        logger = logging.getLogger(__name__)
        if not self.lock.acquire(timeout=3):
            logger.warning("issuer startup stage=worker_busy registry=%d", registry.index)
            raise httpx.PoolTimeout("The issuer is already dispatching another claim.")
        proc = None
        reader = None
        hint = []
        failure = None
        exit_code = None
        started = monotonic()
        try:
            try:
                proc = subprocess.Popen([self.executable], env=self.states[registry.index, registry.subindex],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            except OSError as exc:
                failure = "launch_failed"
                exit_code = exc.errno
                raise httpx.ConnectError("Failed to start official issuer.") from exc
            if getattr(proc, "stdout", None) is not None:
                monitor = Thread(target=self._read_startup_hint, args=(proc.stdout, hint), daemon=True)
                try:
                    monitor.start()
                except RuntimeError:
                    failure = "log_reader_start_failed"
                    proc.stdout.close()
                    raise httpx.ConnectError("Could not monitor official issuer startup.") from None
                reader = monitor
            deadline = started + 25
            while monotonic() < deadline:
                exit_code = proc.poll()
                if exit_code is not None:
                    failure = "process_exited"
                    raise httpx.ConnectError("Official issuer exited before accepting requests.")
                try:
                    # A 404/405 is enough to prove readiness, without querying the remote node for a transaction.
                    client.head(registry.endpoint + "/", timeout=0.5)
                    break
                except httpx.TransportError:
                    sleep(0.2)
            else:
                failure = "listener_timeout"
                raise httpx.ConnectTimeout("Official issuer did not accept connections in time.")
            try:
                return client.post(registry.endpoint + "/v0/issue", json=payload, timeout=14)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                failure = "issue_connect_failed"
                raise
        finally:
            try:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                if reader is not None:
                    reader.join(timeout=1)
                if failure:
                    logger.warning("issuer startup stage=%s registry=%d code=%s hint=%s elapsed=%.2fs",
                                   failure, registry.index, exit_code, hint[0] if hint else "unknown", monotonic() - started)
            finally:
                self.lock.release()


class Issue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["residence", "income"]
    holderDid: str = Field(max_length=96)
    registryIndex: StrictInt = Field(ge=0, lt=2**63)
    registrySubindex: StrictInt = Field(ge=0, lt=2**63)
    validFrom: str = Field(max_length=36)
    validUntil: str = Field(max_length=36)
    buildingId: str | None = Field(default=None, max_length=3)
    monthlyIncome: StrictInt | None = None


def instant(value: str) -> datetime:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("UTC offset required.")
    return stamp.astimezone(timezone.utc)


def build_request(body: Issue, registry: Registry):
    if (body.registryIndex, body.registrySubindex) != (registry.index, registry.subindex):
        raise HTTPException(409, "registry_mismatch")
    if not HOLDER.fullmatch(body.holderDid):
        raise HTTPException(422, "invalid_wallet_holder")
    if body.kind == "residence":
        if body.monthlyIncome is not None or not re.fullmatch(r"(?:[A-D]0[1-4]|E0[12])", body.buildingId or ""):
            raise HTTPException(422, "invalid_residence_attributes")
    elif body.buildingId is not None or body.monthlyIncome != 22500:
        raise HTTPException(422, "invalid_simulated_income")
    try:
        start, end = instant(body.validFrom), instant(body.validUntil)
    except ValueError:
        raise HTTPException(422, "invalid_validity") from None
    if start >= end or end <= datetime.now(timezone.utc):
        raise HTTPException(422, "invalid_validity")
    attribute = KINDS[body.kind][1]
    return {
        "credentialSubject": {"id": body.holderDid, "attributes": {attribute: getattr(body, attribute)}},
        "validFrom": start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "validUntil": end.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "holderRevocable": True, "metadataUrl": {"url": registry.metadata},
    }


def scoped_response(raw: dict, body: Issue, registry: Registry, payload: dict) -> dict:
    tx = raw["txHash"]
    cred = raw["credential"]
    proof = cred["proof"]
    randomness = cred["randomness"]
    suffix = body.holderDid.rsplit(":", 1)[1]
    did = f"did:ccd:testnet:sci:{registry.index}:{registry.subindex}"
    attribute = KINDS[body.kind][1]
    method = proof["verificationMethod"]
    if not (
        HEX64.fullmatch(tx) and cred["id"] == f"{did}/credentialEntry/{suffix}"
        and cred["issuer"].rstrip("/") == f"{did}/issuer"
        and cred["credentialSchema"]["id"] == registry.schema
        and set(cred["type"]) == {"VerifiableCredential", "ConcordiumVerifiableCredential", KINDS[body.kind][0]}
        and cred["credentialSubject"] == payload["credentialSubject"]
        and instant(cred["validFrom"]) == instant(payload["validFrom"])
        and instant(cred["validUntil"]) == instant(payload["validUntil"])
        and proof["type"] == "Ed25519Signature2020" and proof["proofPurpose"] == "assertionMethod"
        and re.fullmatch(r"[a-fA-F0-9]{128}", proof["proofValue"])
        and (method == f"{did}/issuer" or (
            registry.public_key is not None and HOLDER.fullmatch(method)
            and method.rsplit(":", 1)[1] == registry.public_key
        ))
        and isinstance(randomness, dict) and set(randomness) == {attribute} and HEX64.fullmatch(randomness[attribute])
    ):
        raise ValueError("Official issuer returned a credential outside the authorized scope.")
    return {"status": "submitted", "transactionHash": tx.lower(), "holderDid": body.holderDid,
            "proof": {key: proof[key] for key in ("type", "proofPurpose", "verificationMethod", "proofValue")},
            "randomness": randomness}


class Store:
    def __init__(self, path: Path, cipher: Fernet):
        if not path.is_absolute():
            raise ValueError("An absolute persistent SQLite path is required.")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.cipher = path, cipher
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS issuances (
                operation TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, holder_hash TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL, expires REAL NOT NULL, encrypted_response BLOB, observed_tx TEXT
            )""")
            if "observed_tx" not in {item["name"] for item in db.execute("PRAGMA table_info(issuances)")}:
                db.execute("ALTER TABLE issuances ADD COLUMN observed_tx TEXT")

    def connect(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def reserve(self, operation, digest, holder_hash, expires):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM issuances WHERE operation=?", (operation,)).fetchone()
            if row and not hmac.compare_digest(row["fingerprint"], digest):
                raise HTTPException(409, "operation_mismatch")
            if row and row["status"] != "not_submitted":
                return False
            if row:
                db.execute("UPDATE issuances SET status='dispatching' WHERE operation=?", (operation,))
            else:
                try:
                    db.execute("INSERT INTO issuances (operation,fingerprint,holder_hash,status,expires) VALUES (?, ?, ?, 'dispatching', ?)",
                               (operation, digest, holder_hash, expires))
                except sqlite3.IntegrityError:
                    raise HTTPException(409, "holder_already_registered_or_reserved") from None
            db.commit()
            return True

    def finish(self, operation, status, result=None, observed_tx=None):
        encrypted = self.cipher.encrypt(json.dumps(result).encode()) if result else None
        with closing(self.connect()) as db:
            db.execute("UPDATE issuances SET status=?, encrypted_response=?, observed_tx=? WHERE operation=? AND status='dispatching'",
                       (status, encrypted, observed_tx, operation))

    def retire(self, operation):
        # Serializes against reserve(). The tombstone rejects delayed requests on the old operation.
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM issuances WHERE operation=?", (operation,)).fetchone()
            if not row or row["status"] not in {"not_submitted", "retired"}:
                raise HTTPException(409, "issuance_not_safe_to_retry")
            if row["status"] == "not_submitted":
                # The holder was never sent upstream and can be reused by the same wallet.
                db.execute("UPDATE issuances SET status='retired', holder_hash=? WHERE operation=?",
                           ("retired:" + operation, operation))
            db.commit()
        return {"status": "retired"}

    def read(self, operation):
        with closing(self.connect()) as db:
            now = datetime.now(timezone.utc).timestamp()
            db.execute("UPDATE issuances SET encrypted_response=NULL WHERE expires<=? AND encrypted_response IS NOT NULL", (now,))
            row = db.execute("SELECT status, encrypted_response, expires, observed_tx FROM issuances WHERE operation=?", (operation,)).fetchone()
        if row is None:
            raise HTTPException(404, "issuance_not_found")
        if now >= row["expires"]:
            raise HTTPException(410, "credential_expired")
        if row["status"] == "retired":
            return JSONResponse({"status": "retired"})
        if row["status"] == "submitted":
            try:
                return JSONResponse(json.loads(self.cipher.decrypt(row["encrypted_response"])))
            except InvalidToken:
                raise HTTPException(503, "recovery_key_unavailable") from None
        status = "not_submitted" if row["status"] == "not_submitted" else "reconciliation_required"
        info = {"status": status}
        if row["observed_tx"]:
            info["observedTransactionHash"] = row["observed_tx"]
        return JSONResponse(info, status_code=503 if status == "not_submitted" else 202)


def create_app(config=None, transport=None):
    @asynccontextmanager
    async def lifespan(app):
        app.state.registries, app.state.token, app.state.store = config if config is not None else settings()
        with (tempfile.TemporaryDirectory(prefix="zrent-issuer-") as workdir,
              httpx.Client(timeout=httpx.Timeout(28, connect=4), follow_redirects=False, trust_env=False,
                           transport=transport) as client):
            app.state.client = client
            app.state.managed_issuer = (
                ManagedIssuer(Path(workdir), app.state.registries) if os.getenv("ZRENT_ISSUER_BINARY_PATH") else None
            )
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def trusted(request: Request, authorization: str | None = Header(default=None)):
        expected = ("Bearer " + request.app.state.token).encode()
        if not hmac.compare_digest((authorization or "").encode(), expected):
            raise HTTPException(403, "private_issuer_required")

    @app.middleware("http")
    async def no_cache(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(_request, _error):
        return JSONResponse({"detail": "invalid_issuance_request"}, status_code=422)

    @app.get("/health")
    def health():
        return {"ok": True, "enabledKinds": sorted(app.state.registries)}

    @app.get("/v1/issuances/{operation}", dependencies=[Depends(trusted)])
    def read(operation: str):
        if not OPERATION.fullmatch(operation):
            raise HTTPException(422, "invalid_operation")
        return app.state.store.read(operation)

    @app.post("/v1/issuances/{operation}/retire", dependencies=[Depends(trusted)])
    def retire(operation: str):
        if not OPERATION.fullmatch(operation):
            raise HTTPException(422, "invalid_operation")
        return app.state.store.retire(operation)

    @app.post("/v1/issuances/{operation}", dependencies=[Depends(trusted)])
    def issue(operation: str, body: Issue):
        if not OPERATION.fullmatch(operation):
            raise HTTPException(422, "invalid_operation")
        registry = app.state.registries.get(body.kind)
        if registry is None:
            raise HTTPException(503, "issuer_kind_unavailable")
        payload = build_request(body, registry)
        scope = [body.kind, registry.index, registry.subindex, registry.schema, payload]
        digest = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
        holder_hash = hashlib.sha256(f"{registry.index}:{registry.subindex}:{body.holderDid}".encode()).hexdigest()
        store = app.state.store
        if store.reserve(operation, digest, holder_hash, instant(body.validUntil).timestamp()):
            observed_tx = None
            try:
                worker = app.state.managed_issuer
                if worker is not None:
                    response = worker.submit(registry, payload, app.state.client)
                else:
                    response = app.state.client.post(registry.endpoint + "/v0/issue", json=payload)
                response.raise_for_status()
                raw = response.json()
                if isinstance(raw, dict) and isinstance(raw.get("txHash"), str) and HEX64.fullmatch(raw["txHash"]):
                    observed_tx = raw["txHash"].lower()
                result = scoped_response(raw, body, registry, payload)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                # The HTTP request could not have reached the official issuer.
                store.finish(operation, "not_submitted")
            except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, AttributeError):
                # The official issuer registers before constructing the wallet response. Never blind-retry.
                store.finish(operation, "reconciliation_required", observed_tx=observed_tx)
            else:
                store.finish(operation, "submitted", result)
        return store.read(operation)

    return app


app = create_app()
