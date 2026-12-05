"""FastAPI entry point for the first PostgreSQL-backed workflow."""

import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from starlette.exceptions import HTTPException

from shared_ledger.application.budgets import BudgetService
from shared_ledger.application.common import control
from shared_ledger.application.identity import IdentityService
from shared_ledger.application.invitations import InvitationService
from shared_ledger.application.ledger_history import LedgerHistoryService
from shared_ledger.application.ledger_lifecycle import LedgerLifecycleService
from shared_ledger.application.ledgers import LedgerQuery, LedgerService, NewLedger
from shared_ledger.application.pending_actions import PendingActionService
from shared_ledger.application.policies import policy_documents
from shared_ledger.application.records import RecordService
from shared_ledger.application.settlements import SettlementService
from shared_ledger.application.statistics import StatisticsService
from shared_ledger.domain.errors import DomainError, invalid
from shared_ledger.storage.database import make_engine

from .body import RequestBoundary
from .budget_routes import create_budget_router
from .dependencies import (
    PREFIX,
    BearerToken,
    BusinessEpoch,
    IdempotencyKey,
)
from .dependencies import (
    info as _info,
)
from .history_routes import create_history_router
from .invitation_routes import create_invitation_router
from .lifecycle_routes import create_lifecycle_router
from .pending_routes import create_pending_router
from .record_routes import create_record_router
from .responses import failure, success
from .schemas import LedgerInput, LedgerListInput, LoginInput, RegisterInput
from .settlement_routes import create_settlement_router

_LOG = logging.getLogger(__name__)


def _configured_key() -> bytes:
    raw = os.environ.get("REGISTRATION_RECEIPT_KEY", "")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
        raise RuntimeError("Set REGISTRATION_RECEIPT_KEY to 32 random bytes in hex.")
    return bytes.fromhex(raw)


def create_app(
    *, engine: Engine | None = None, receipt_key: bytes | None = None
) -> FastAPI:
    key = _configured_key() if receipt_key is None else receipt_key
    if len(key) != 32:
        raise ValueError("The receipt key must contain 32 bytes.")
    database = make_engine() if engine is None else engine
    sessions = sessionmaker(database)
    identity = IdentityService(sessions, key)
    ledgers = LedgerService(sessions)
    invitations = InvitationService(sessions)
    records = RecordService(sessions)
    settlements = SettlementService(sessions)
    budgets = BudgetService(sessions)
    statistics = StatisticsService(sessions)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if engine is None:
                database.dispose()

    app = FastAPI(title="多人共享记账系统", version="0.1.0", lifespan=lifespan)
    app.add_middleware(RequestBoundary)
    router = APIRouter(prefix=PREFIX)

    @app.exception_handler(DomainError)
    async def business_error(request: Request, error: DomainError) -> JSONResponse:
        return failure(_info(request), error)

    @app.exception_handler(RequestValidationError)
    async def validation_error(
        request: Request, _error: RequestValidationError
    ) -> JSONResponse:
        # FastAPI's default validation body may include rejected passwords or tokens.
        return failure(_info(request), DomainError("VALIDATION_ERROR"))

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException) -> JSONResponse:
        code = {
            400: "MALFORMED_REQUEST",
            404: "RESOURCE_NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
        }.get(error.status_code, "INTERNAL_ERROR")
        return failure(
            _info(request), DomainError(code), allow=(error.headers or {}).get("Allow")
        )

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, error: SQLAlchemyError) -> JSONResponse:
        info = _info(request)
        _LOG.error(
            "Database failure for request %s (%s)",
            info.request_id,
            type(error).__name__,
        )
        code = "INTERNAL_ERROR"
        if isinstance(error, OperationalError) or getattr(
            error, "connection_invalidated", False
        ):
            code = "DEPENDENCY_UNAVAILABLE"
            info.business_epoch = None
        return failure(info, DomainError(code))

    @router.get("/system/context")
    def system_context(request: Request) -> JSONResponse:
        info = _info(request)
        with sessions() as db:
            instance = control(db, info, lock=False)
            return success(
                info,
                {"service_mode": instance.service_mode, "storage_mode": "CLOUD_SHARED"},
            )

    @router.get("/auth/policies")
    def policies(request: Request) -> JSONResponse:
        info = _info(request)
        with sessions() as db:
            control(db, info, lock=False)
            return success(info, policy_documents())

    @router.post("/auth/register", status_code=201)
    def register(
        request: Request, body: RegisterInput, key: IdempotencyKey
    ) -> JSONResponse:
        if (
            body.password.get_secret_value()
            != body.password_confirmation.get_secret_value()
        ):
            raise invalid("password_confirmation")
        info = _info(request)
        result, replayed = identity.register(info, body.command(), key)
        return success(
            info, result, status=201, location=f"{PREFIX}/me", replayed=replayed
        )

    @router.post("/auth/login", status_code=201)
    def login(request: Request, body: LoginInput) -> JSONResponse:
        info = _info(request)
        result = identity.login(
            info,
            body.username.lower(),
            body.password.get_secret_value(),
            body.agreements.command(),
            source=request.client.host if request.client else "unknown",
        )
        location = f"{PREFIX}/me/sessions/{result['session']['id']}"
        return success(info, result, status=201, location=location)

    @router.post("/auth/logout")
    def logout(request: Request, token: BearerToken) -> JSONResponse:
        info = _info(request)
        identity.logout(info, token)
        return success(info, None)

    @router.get("/me")
    def profile(request: Request, token: BearerToken) -> JSONResponse:
        info = _info(request)
        return success(info, identity.profile(info, token))

    @router.get("/me/sessions/{session_id}")
    def get_session(
        request: Request, session_id: UUID, token: BearerToken
    ) -> JSONResponse:
        info = _info(request)
        return success(info, identity.get_session(info, token, session_id))

    @router.post("/ledgers", status_code=201)
    def create_ledger(
        request: Request,
        token: BearerToken,
        body: LedgerInput,
        epoch: BusinessEpoch,
        key: IdempotencyKey,
    ) -> JSONResponse:
        info = _info(request)
        result, replayed = ledgers.create(
            info, token, epoch, key, NewLedger(body.name, body.description)
        )
        location = f"{PREFIX}/ledgers/{result['id']}"
        return success(info, result, status=201, location=location, replayed=replayed)

    @router.get("/ledgers")
    def list_ledgers(
        request: Request,
        token: BearerToken,
        filters: Annotated[LedgerListInput, Query()],
    ) -> JSONResponse:
        info = _info(request)
        return success(
            info, ledgers.list(info, token, LedgerQuery(**filters.model_dump()))
        )

    @router.get("/ledgers/{ledger_id}")
    def get_ledger(
        request: Request, ledger_id: UUID, token: BearerToken
    ) -> JSONResponse:
        info = _info(request)
        return success(info, ledgers.get(info, token, ledger_id))

    app.include_router(router)
    app.include_router(
        create_pending_router(PendingActionService(sessions)), prefix=PREFIX
    )
    app.include_router(
        create_history_router(LedgerHistoryService(sessions)), prefix=PREFIX
    )
    app.include_router(
        create_lifecycle_router(LedgerLifecycleService(sessions)), prefix=PREFIX
    )
    app.include_router(create_invitation_router(invitations), prefix=PREFIX)
    app.include_router(create_record_router(records), prefix=PREFIX)
    app.include_router(create_settlement_router(settlements), prefix=PREFIX)
    app.include_router(create_budget_router(budgets, statistics), prefix=PREFIX)
    return app
