"""FastAPI application factory for ZRent S1 backend."""
import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
import logging
import os
from pathlib import Path
import subprocess
import sys

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.concurrency import run_in_threadpool

from app.api.commitment_routes import original_commitment_router, router as commitment_router
from app.api.facility_access import router as access_router
from app.api.routes import router as api_router
from app.issuer.credential_resources import PublicCredentialResources
from app.business.catalog import RoomCatalog
from app.business.contracts import FACILITY_ACTIONS, ErrorDetail, ErrorEnvelope, NextAction
from app.business.facility_contracts import facility_validation_message
from app.business.facility_access import FacilityAccess, audit_access
from app.business.facility_calendar import CalendarAvailability
from app.business.facility_time import utc_text
from app.business.service import DomainError, ZRentService
from app.config import Settings
from app.db.database import Database
from app.issuer.sign_commitments import load_signer
from app.issuer.track_residence import ResidenceIssuanceTracker
from app.issuer.wallet_claims import WalletClaims
from app.api.wallet_claims import router as wallet_claim_router
from app.payments.service import PaymentService
from app.runtime.conversation import ConversationRuntime
from app.runtime.facility_tools import FacilityTools
from app.runtime.opencode import OpenCodeClient
from app.trust.badge import AgentBadgeGate
from app.trust.registry import RegistryBadgeGate
from app.zk.verifier import CryptoVerifierClient, HttpConcordiumVerifier


class WorkspacePageAliases:
    """Use the deployed SPA entry for bookmarked business pages without redirecting the browser."""
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (scope["type"] == "http" and scope["method"] in {"GET", "HEAD"}
                and scope["path"] in {"/precheck", "/precheck/", "/residency", "/residency/"}):
            scope = {**scope, "path": "/status", "raw_path": b"/status"}
        await self.app(scope, receive, send)


def create_app(
    *,
    settings: Settings | None = None,
    verifier: CryptoVerifierClient | None = None,
    badge_gate: AgentBadgeGate | None = None,
    opencode: OpenCodeClient | None = None,
    facility_clock: Callable[[], datetime] | None = None,
    facility_calendar: CalendarAvailability | None = None,
) -> FastAPI:
    cfg = settings or Settings()
    db = Database(cfg.zrent_db_path)
    catalog = RoomCatalog(cfg.zrent_rooms_path)
    zk_verifier = verifier or HttpConcordiumVerifier(cfg.zrent_concordium_verifier_url)
    if badge_gate is not None:
        gate = badge_gate
    elif cfg.zrent_agent_registry_index is None:
        # No live CIS-8004 registry configured (demo): fall back to the simple
        # badge gate instead of failing closed with 503 registry_unconfigured.
        # Set ZRENT_AGENT_REGISTRY_INDEX (+ token id / contract name) to use
        # the Registry gate once the agent is registered on testnet.
        gate = AgentBadgeGate(mode=cfg.zrent_agent_badge_mode)
    else:
        gate = RegistryBadgeGate(cfg)
    service = ZRentService(
        settings=cfg,
        db=db,
        catalog=catalog,
        verifier=zk_verifier,
        badge_gate=gate,
        facility_clock=facility_clock,
        facility_calendar=facility_calendar,
    )

    issuance = ResidenceIssuanceTracker(db, catalog, cfg)
    payments = PaymentService(service)
    access = FacilityAccess(service)
    # Commitment-proof signer for Residence replacement issuance (registry 13234).
    # Loaded from Settings; a misconfigured seed disables signing (endpoints
    # return 503 commitment_signer_unavailable) instead of taking the backend
    # down, and a warning is logged so the operator can fix the config.
    # No seed value is ever logged.
    commitment_signer = None
    if cfg.zrent_commitment_signer_enabled:
        try:
            seed_hex = (
                cfg.zrent_commitment_signer_seed_hex.get_secret_value()
                if cfg.zrent_commitment_signer_seed_hex is not None else None
            )
            commitment_signer = load_signer(
                seed_hex, cfg.zrent_commitment_signer_seed_file,
                cfg.zrent_commitment_issuer_public_key,
            )
        except ValueError as exc:
            logging.getLogger(__name__).warning("Commitment signer disabled: %s", exc)
            commitment_signer = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        bridge_process = None
        bridge_url = cfg.zrent_issuer_bridge_url
        if (cfg.zrent_concordium_network == "testnet" and os.getenv("ZRENT_ISSUER_BINARY_PATH")
                and bridge_url and bridge_url.host == "127.0.0.1" and bridge_url.port == 8100):
            try:
                bridge_process = subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", "app.issuer.deployed_bridge:app",
                     "--app-dir", str(Path(__file__).resolve().parents[1]),
                     "--host", "127.0.0.1", "--port", "8100", "--no-access-log"],
                    stdin=subprocess.DEVNULL,
                )
            except OSError:
                logging.getLogger(__name__).warning("Could not start the managed Testnet issuer bridge.")
        workers = [
            asyncio.create_task(service_worker.run())
            for service_worker in (issuance, payments)
            if service_worker.enabled
        ]
        try:
            yield
        finally:
            if bridge_process is not None and bridge_process.poll() is None:
                bridge_process.terminate()
                try:
                    await asyncio.to_thread(bridge_process.wait, 4)
                except subprocess.TimeoutExpired:
                    bridge_process.kill()
                    await asyncio.to_thread(bridge_process.wait)
            for worker in workers:
                worker.cancel()
            for worker in workers:
                with suppress(asyncio.CancelledError):
                    await worker

    app = FastAPI(
        title="ZRent Agent S1 Business API",
        version=cfg.zrent_contract_version,
        lifespan=lifespan,
    )
    app.state.residence_issuance = issuance
    app.state.wallet_claims = WalletClaims(service, issuance)
    app.state.commitment_signer = commitment_signer
    app.state.payments = payments
    app.add_middleware(WorkspacePageAliases)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(PublicCredentialResources)
    app.state.zrent_service = service
    app.state.facility_access = access
    app.state.settings = cfg
    app.state.facility_tools = FacilityTools(service)
    if opencode is None and cfg.zrent_opencode_url is not None:
        password = cfg.zrent_opencode_password
        opencode = OpenCodeClient(
            str(cfg.zrent_opencode_url), password.get_secret_value() if password else None,
            enable_facilities=cfg.zrent_enable_facilities,
        )
    app.state.conversation_runtime = ConversationRuntime(service, opencode) if opencode else None

    def audit_access_rejection(actor: str, action: str, code: str) -> None:
        with db.write_transaction() as conn:
            audit_access(conn, actor, action, code, utc_text(access.clock()))

    @app.exception_handler(DomainError)
    async def handle_domain_error(_request: Request, exc: DomainError) -> JSONResponse:
        envelope = ErrorEnvelope(
            error=ErrorDetail(
                code=exc.code,
                retryable=exc.retryable,
                nextAction=exc.next_action,
                message=exc.message,
            )
        )
        headers = dict(exc.headers or {})
        route = getattr(_request.scope.get("route"), "name", "") or ""
        if route.startswith("access_"):
            headers["Cache-Control"] = "no-store"
            actor = getattr(_request.state, "access_actor", None)
            if actor is not None:
                await run_in_threadpool(audit_access_rejection, actor, route.removeprefix("access_"), exc.code)
        if route in {"query_facility_slots", "invoke_facility_tool"}:
            headers["Cache-Control"] = "no-store"
        return JSONResponse(status_code=exc.status_code, content=envelope.model_dump(), headers=headers)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        route = getattr(_request.scope.get("route"), "name", None)
        if route and route.startswith("access_"):
            error = (DomainError(422, "invalid_input", "Invalid facility access request.") if access.enabled
                     else DomainError(422, "unsupported_action", "Facility entry is disabled."))
            return await handle_domain_error(_request, error)
        action = exc.body.get("action") if isinstance(exc.body, dict) else None
        if route in {
            "list_facilities", "query_facility_slots", "invoke_facility_tool",
            "create_facility_blackout", "lift_facility_blackout", "update_facility_resource_rule",
        } or (route == "create_request" and isinstance(action, str) and action in FACILITY_ACTIONS):
            return await handle_domain_error(
                _request, DomainError(422, "invalid_input", facility_validation_message(exc.errors()))
            )
        # Never echo raw sensitive values back in error responses
        bad_fields = [
            ".".join(str(part) for part in err.get("loc", []))
            for err in exc.errors()
            if err["type"] != "extra_forbidden"
        ]
        envelope = ErrorEnvelope(
            error=ErrorDetail(
                code="invalid_input",
                retryable=False,
                nextAction=NextAction.none,
                message=f"请求参数校验失败，请检查字段: {', '.join(bad_fields)}",
            )
        )
        return JSONResponse(status_code=422, content=envelope.model_dump())

    @app.get("/health")
    def health() -> dict:
        return {
            "ok": True,
            "service": "zrent-backend-s1",
            "agentConfigured": app.state.conversation_runtime is not None,
            "contractVersion": cfg.zrent_contract_version,
            "facilitiesEnabled": cfg.zrent_enable_facilities,
            "siteAccessEnabled": access.enabled,
            "paymentsEnabled": payments.enabled,
            "residenceIssuerTrackingEnabled": issuance.enabled,
            "residenceCommitmentSigningEnabled": issuance.enabled and app.state.commitment_signer is not None,
            "incomeWalletClaimConfigured": app.state.wallet_claims.enabled("income"),
            "residenceWalletClaimConfigured": app.state.wallet_claims.enabled("residence"),
            "publicDemoIncomeEnabled": app.state.wallet_claims.enabled("income") and cfg.zrent_public_demo_income_daily_limit > 0,
            "roomsLoaded": len(catalog.rooms_list),
        }

    app.include_router(api_router)
    app.include_router(access_router)
    app.include_router(commitment_router)
    app.include_router(original_commitment_router)
    app.include_router(wallet_claim_router)
    return app


app = create_app()
