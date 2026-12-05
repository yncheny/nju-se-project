"""HTTP routes for budgets, budget alerts and ledger statistics."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from shared_ledger.application.budgets import (
    BudgetCommand,
    BudgetQuery,
    BudgetService,
)
from shared_ledger.application.statistics import StatisticsPeriod, StatisticsService

from .dependencies import PREFIX, BearerToken, BusinessEpoch, IdempotencyKey, info
from .responses import success
from .schemas import (
    BudgetAlertInput,
    BudgetInput,
    BudgetListInput,
    BudgetUpdateInput,
    CategoryStatisticsInput,
    MemberStatisticsInput,
    StatisticsQueryInput,
    TimeSeriesInput,
    VersionInput,
)


def _period(filters: StatisticsQueryInput) -> StatisticsPeriod:
    return StatisticsPeriod(filters.start_at, filters.end_at)


def create_budget_router(
    budgets: BudgetService, statistics: StatisticsService
) -> APIRouter:
    router = APIRouter()

    @router.post("/ledgers/{ledger_id}/budgets", status_code=201)
    def create_budget(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        key: IdempotencyKey,
        body: BudgetInput,
    ) -> JSONResponse:
        meta = info(request)
        payload, replayed = budgets.create(
            meta,
            token,
            epoch,
            ledger_id,
            key,
            BudgetCommand(
                body.category_code,
                body.start_at,
                body.end_at,
                body.limit_amount,
            ),
        )
        return success(
            meta,
            payload,
            status=201,
            location=f"{PREFIX}/ledgers/{ledger_id}/budgets/{payload['id']}",
            replayed=replayed,
        )

    @router.get("/ledgers/{ledger_id}/budgets")
    def list_budgets(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[BudgetListInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            budgets.list(meta, token, ledger_id, BudgetQuery(**filters.model_dump())),
        )

    @router.get("/ledgers/{ledger_id}/budgets/{budget_id}")
    def get_budget(
        request: Request, ledger_id: UUID, budget_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, budgets.get(meta, token, ledger_id, budget_id))

    @router.patch("/ledgers/{ledger_id}/budgets/{budget_id}")
    def update_budget(
        request: Request,
        ledger_id: UUID,
        budget_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: BudgetUpdateInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            budgets.update_limit(
                meta,
                token,
                epoch,
                ledger_id,
                budget_id,
                body.expected_version,
                body.limit_amount,
            ),
        )

    @router.post("/ledgers/{ledger_id}/budgets/{budget_id}/disablings")
    def disable_budget(
        request: Request,
        ledger_id: UUID,
        budget_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: VersionInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            budgets.disable(
                meta,
                token,
                epoch,
                ledger_id,
                budget_id,
                body.expected_version,
            ),
        )

    @router.get("/ledgers/{ledger_id}/budget-alerts")
    def list_budget_alerts(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[BudgetAlertInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta, budgets.alerts(meta, token, ledger_id, **filters.model_dump())
        )

    @router.get("/ledgers/{ledger_id}/statistics/summary")
    def statistics_summary(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[StatisticsQueryInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta, statistics.summary(meta, token, ledger_id, _period(filters))
        )

    @router.get("/ledgers/{ledger_id}/statistics/categories")
    def statistics_categories(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[CategoryStatisticsInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            statistics.categories(
                meta,
                token,
                ledger_id,
                _period(filters),
                **filters.model_dump(exclude={"start_at", "end_at"}),
            ),
        )

    @router.get("/ledgers/{ledger_id}/statistics/members")
    def statistics_members(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[MemberStatisticsInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            statistics.members(
                meta,
                token,
                ledger_id,
                _period(filters),
                **filters.model_dump(exclude={"start_at", "end_at"}),
            ),
        )

    @router.get("/ledgers/{ledger_id}/statistics/time-series")
    def statistics_time_series(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[TimeSeriesInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            statistics.time_series(
                meta,
                token,
                ledger_id,
                _period(filters),
                **filters.model_dump(exclude={"start_at", "end_at"}),
            ),
        )

    return router
