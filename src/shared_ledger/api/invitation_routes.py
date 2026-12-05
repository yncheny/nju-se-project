"""HTTP routes for invitations, membership confirmation and member queries."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from shared_ledger.application.invitations import (
    InvitationQuery,
    InvitationService,
    MemberQuery,
    NewInvitation,
)

from .dependencies import PREFIX, BearerToken, BusinessEpoch, IdempotencyKey, info
from .responses import success
from .schemas import (
    AdminInvitationListInput,
    InvitationDecisionInput,
    InvitationExitInput,
    InvitationInput,
    MemberListInput,
    ReceivedInvitationListInput,
    VersionInput,
)


def create_invitation_router(service: InvitationService) -> APIRouter:
    router = APIRouter()

    @router.post("/ledgers/{ledger_id}/invitations")
    def invite(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        key: IdempotencyKey,
        body: InvitationInput,
    ) -> JSONResponse:
        meta = info(request)
        result, replayed, status = service.invite(
            meta,
            token,
            epoch,
            ledger_id,
            key,
            NewInvitation(body.invitee_user_id),
        )
        location = None
        if status == 201:
            location = (
                f"{PREFIX}/ledgers/{ledger_id}/invitations/{result['invitation']['id']}"
            )
        return success(
            meta, result, status=status, location=location, replayed=replayed
        )

    @router.get("/ledgers/{ledger_id}/invitations")
    def list_admin_invitations(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[AdminInvitationListInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        query = InvitationQuery(**filters.model_dump())
        return success(meta, service.list_admin(meta, token, ledger_id, query))

    @router.get("/ledgers/{ledger_id}/invitations/{invitation_id}")
    def get_admin_invitation(
        request: Request, ledger_id: UUID, invitation_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.get_admin(meta, token, ledger_id, invitation_id))

    @router.get("/me/invitations")
    def list_received_invitations(
        request: Request,
        token: BearerToken,
        filters: Annotated[ReceivedInvitationListInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        query = InvitationQuery(**filters.model_dump())
        return success(meta, service.list_received(meta, token, query))

    @router.get("/me/invitations/{invitation_id}")
    def get_received_invitation(
        request: Request, invitation_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.get_received(meta, token, invitation_id))

    @router.post("/me/invitations/{invitation_id}/acceptances")
    def accept_invitation(
        request: Request,
        invitation_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: VersionInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.accept(meta, token, epoch, invitation_id, body.expected_version),
        )

    @router.post("/me/invitations/{invitation_id}/declines")
    def decline_invitation(
        request: Request,
        invitation_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: InvitationExitInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.decline(
                meta, token, epoch, invitation_id, body.expected_version, body.reason
            ),
        )

    @router.post("/me/invitations/{invitation_id}/withdrawals")
    def withdraw_invitation(
        request: Request,
        invitation_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: InvitationExitInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.withdraw(
                meta, token, epoch, invitation_id, body.expected_version, body.reason
            ),
        )

    @router.post("/ledgers/{ledger_id}/invitations/{invitation_id}/confirmations")
    def confirm_membership(
        request: Request,
        ledger_id: UUID,
        invitation_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: VersionInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.confirm(
                meta,
                token,
                epoch,
                ledger_id,
                invitation_id,
                body.expected_version,
            ),
        )

    @router.post("/ledgers/{ledger_id}/invitations/{invitation_id}/cancellations")
    def cancel_invitation(
        request: Request,
        ledger_id: UUID,
        invitation_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: InvitationDecisionInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.cancel(
                meta,
                token,
                epoch,
                ledger_id,
                invitation_id,
                body.expected_version,
                body.reason,
            ),
        )

    @router.post("/ledgers/{ledger_id}/invitations/{invitation_id}/rejections")
    def reject_membership_application(
        request: Request,
        ledger_id: UUID,
        invitation_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: InvitationDecisionInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.reject(
                meta,
                token,
                epoch,
                ledger_id,
                invitation_id,
                body.expected_version,
                body.reason,
            ),
        )

    @router.get("/ledgers/{ledger_id}/members")
    def list_members(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[MemberListInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.list_members(
                meta, token, ledger_id, MemberQuery(**filters.model_dump())
            ),
        )

    @router.get("/ledgers/{ledger_id}/me/membership")
    def my_membership(
        request: Request, ledger_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.my_membership(meta, token, ledger_id))

    return router
