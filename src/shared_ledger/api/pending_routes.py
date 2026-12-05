"""Personal pending business actions."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from shared_ledger.application.pending_actions import PendingActionService, PendingScope

from .dependencies import BearerToken, info
from .responses import success
from .schemas import InputModel, Text


class PendingScopeInput(InputModel):
    type: (
        Literal[
            "INVITATION_ACCEPT",
            "INVITATION_REVIEW",
            "RECORD_CONFIRM",
            "RECORD_REVIEW",
            "SETTLEMENT_PAY",
            "SETTLEMENT_RECEIVE",
            "SETTLEMENT_REQUEST_DECIDE",
        ]
        | None
    ) = None
    ledger_id: UUID | None = None


class PendingListInput(PendingScopeInput):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    sort: Annotated[Text, Field(min_length=1, max_length=24)] = "-created_at,-key"


def create_pending_router(service: PendingActionService) -> APIRouter:
    router = APIRouter(prefix="/me/pending-actions")

    @router.get("")
    def list_actions(
        request: Request,
        token: BearerToken,
        filters: Annotated[PendingListInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.list(
                meta,
                token,
                PendingScope(filters.type, filters.ledger_id),
                page=filters.page,
                page_size=filters.page_size,
                sort=filters.sort,
            ),
        )

    @router.get("/summary")
    def summary(
        request: Request,
        token: BearerToken,
        filters: Annotated[PendingScopeInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta, service.summary(meta, token, PendingScope(**filters.model_dump()))
        )

    return router
