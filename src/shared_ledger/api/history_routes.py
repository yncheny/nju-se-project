"""Ledger business event search and detail endpoints."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, Field

from shared_ledger.application.ledger_history import EventQuery, LedgerHistoryService

from .dependencies import BearerToken, info
from .responses import success
from .schemas import InputModel, Text


class EventQueryInput(InputModel):
    page: Annotated[int, Field(ge=1, le=9_007_199_254_740_991)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20
    actor_user_id: UUID | None = None
    object_type: (
        Literal[
            "LEDGER",
            "INVITATION",
            "MEMBERSHIP",
            "RECORD",
            "SETTLEMENT",
            "SETTLEMENT_REQUEST",
            "SETTLEMENT_GENERATION",
            "BUDGET",
        ]
        | None
    ) = None
    object_id: UUID | None = None
    event_type: Annotated[Text, Field(min_length=1, max_length=32)] | None = None
    created_from: AwareDatetime | None = None
    created_before: AwareDatetime | None = None
    sort: Annotated[Text, Field(min_length=1, max_length=24)] = "-created_at,-id"


def create_history_router(history: LedgerHistoryService) -> APIRouter:
    router = APIRouter(prefix="/ledgers/{ledger_id}/events")

    @router.get("")
    def list_events(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[EventQueryInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            history.list(meta, token, ledger_id, EventQuery(**filters.model_dump())),
        )

    @router.get("/{event_id}")
    def get_event(
        request: Request,
        ledger_id: UUID,
        event_id: UUID,
        token: BearerToken,
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, history.get(meta, token, ledger_id, event_id))

    return router
