"""FastAPI application factory for ZRent S1 backend."""
import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import router as api_router
from app.business.catalog import RoomCatalog
from app.business.contracts import ErrorDetail, ErrorEnvelope, NextAction
from app.business.service import DomainError, ZRentService
from app.config import Settings
from app.db.database import Database
from app.issuer.track_residence import ResidenceIssuanceTracker
from app.runtime.conversation import ConversationRuntime
from app.runtime.opencode import OpenCodeClient
from app.trust.badge import AgentBadgeGate
from app.zk.verifier import CryptoVerifierClient, HttpConcordiumVerifier


def create_app(
    *,
    settings: Settings | None = None,
    verifier: CryptoVerifierClient | None = None,
    badge_gate: AgentBadgeGate | None = None,
    opencode: OpenCodeClient | None = None,
) -> FastAPI:
    cfg = settings or Settings()
    db = Database(cfg.zrent_db_path)
    catalog = RoomCatalog(cfg.zrent_rooms_path)
    zk_verifier = verifier or HttpConcordiumVerifier(cfg.zrent_concordium_verifier_url)
    gate = badge_gate or AgentBadgeGate(
        mode=cfg.zrent_agent_badge_mode,
        profile_id=cfg.zrent_default_agent_profile_id,
    )
    service = ZRentService(
        settings=cfg,
        db=db,
        catalog=catalog,
        verifier=zk_verifier,
        badge_gate=gate,
    )

    issuance = ResidenceIssuanceTracker(db, catalog, cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not issuance.enabled:
            yield
            return
        worker = asyncio.create_task(issuance.run())
        try:
            yield
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    app = FastAPI(
        title="ZRent Agent S1 Business API",
        version=cfg.zrent_contract_version,
        lifespan=lifespan,
    )
    app.state.residence_issuance = issuance
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.zrent_service = service
    app.state.settings = cfg
    if opencode is None and cfg.zrent_opencode_url is not None:
        password = cfg.zrent_opencode_password
        opencode = OpenCodeClient(
            str(cfg.zrent_opencode_url), password.get_secret_value() if password else None,
        )
    app.state.conversation_runtime = ConversationRuntime(service, opencode) if opencode else None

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
        return JSONResponse(status_code=exc.status_code, content=envelope.model_dump())

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # Never echo raw sensitive values back in error responses
        bad_fields = [
            ".".join(str(part) for part in err.get("loc", []))
            for err in exc.errors()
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
            "contractVersion": cfg.zrent_contract_version,
            "facilitiesEnabled": cfg.zrent_enable_facilities,
            "siteAccessEnabled": cfg.zrent_enable_site_access,
            "roomsLoaded": len(catalog.rooms_list),
        }

    app.include_router(api_router)
    return app


app = create_app()
