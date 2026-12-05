"""Ledger configuration, closure, member roles and self-exit HTTP endpoints."""

from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from shared_ledger.application.ledger_lifecycle import LedgerLifecycleService
from shared_ledger.domain.errors import invalid

from .dependencies import BearerToken, BusinessEpoch, info
from .responses import success
from .schemas import (
    LedgerUpdateInput,
    MemberRoleInput,
    MembershipExitInput,
    VersionInput,
)


def create_lifecycle_router(service: LedgerLifecycleService) -> APIRouter:
    router = APIRouter(prefix="/ledgers/{ledger_id}")

    @router.patch("")
    def update(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: LedgerUpdateInput,
    ) -> JSONResponse:
        changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
        if not changes or ("name" in changes and changes["name"] is None):
            raise invalid("name")
        meta = info(request)
        return success(
            meta,
            service.update(
                meta, token, epoch, ledger_id, body.expected_version, changes
            ),
        )

    @router.get("/closure-check")
    def closure_check(
        request: Request, ledger_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.closure_check(meta, token, ledger_id))

    @router.post("/closures")
    def close(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: VersionInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta, service.close(meta, token, epoch, ledger_id, body.expected_version)
        )

    @router.patch("/members/{membership_id}/role")
    def change_role(
        request: Request,
        ledger_id: UUID,
        membership_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: MemberRoleInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.change_role(
                meta,
                token,
                epoch,
                ledger_id,
                membership_id,
                body.expected_version,
                body.role,
            ),
        )

    @router.get("/me/membership/exit-check")
    def exit_check(
        request: Request, ledger_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.exit_check(meta, token, ledger_id))

    @router.post("/me/membership/exits")
    def exit_ledger(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: MembershipExitInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.exit(
                meta,
                token,
                epoch,
                ledger_id,
                body.expected_version,
                body.expected_episode_id,
            ),
        )

    return router
