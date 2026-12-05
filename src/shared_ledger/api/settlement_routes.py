"""HTTP routes for settlements, balances and attached requests."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from shared_ledger.application.settlements import (
    Decision,
    RequestQuery,
    SettlementQuery,
    SettlementService,
    SourceBasis,
)
from shared_ledger.domain.errors import DomainError

from .dependencies import PREFIX, BearerToken, BusinessEpoch, IdempotencyKey, info
from .responses import success
from .schemas import (
    NotReceivedInput,
    ReceiptConfirmationInput,
    SettlementActionInput,
    SettlementDecisionInput,
    SettlementListInput,
    SettlementNoteInput,
    SettlementRequestInput,
    SettlementRequestListInput,
    SourceBasisInput,
)


def _basis(body: SourceBasisInput) -> SourceBasis:
    return SourceBasis(
        body.expected_root_version,
        body.expected_adjustment_version,
        body.expected_settlement_version,
    )


def create_settlement_router(service: SettlementService) -> APIRouter:
    router = APIRouter()

    @router.get("/ledgers/{ledger_id}/settlement-balances")
    def list_balances(
        request: Request, ledger_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.balances(meta, token, ledger_id))

    @router.post("/ledgers/{ledger_id}/records/{root_record_id}/settlement-previews")
    def preview_settlement(
        request: Request,
        ledger_id: UUID,
        root_record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: SourceBasisInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.preview(
                meta, token, epoch, ledger_id, root_record_id, _basis(body)
            ),
        )

    @router.post(
        "/ledgers/{ledger_id}/records/{root_record_id}/settlement-generations",
        status_code=201,
    )
    def generate_settlements(
        request: Request,
        ledger_id: UUID,
        root_record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        key: IdempotencyKey,
        body: SourceBasisInput,
    ) -> JSONResponse:
        meta = info(request)
        payload, replayed = service.generate(
            meta,
            token,
            epoch,
            ledger_id,
            root_record_id,
            key,
            _basis(body),
        )
        return success(
            meta,
            payload,
            status=201,
            location=f"{PREFIX}/ledgers/{ledger_id}/settlement-generations/{payload['id']}",
            replayed=replayed,
        )

    @router.get("/ledgers/{ledger_id}/settlement-generations/{generation_id}")
    def get_generation(
        request: Request,
        ledger_id: UUID,
        generation_id: UUID,
        token: BearerToken,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta, service.get_generation(meta, token, ledger_id, generation_id)
        )

    @router.get("/ledgers/{ledger_id}/settlements")
    def list_settlements(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[SettlementListInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.list(
                meta, token, ledger_id, SettlementQuery(**filters.model_dump())
            ),
        )

    @router.get("/ledgers/{ledger_id}/settlements/{settlement_id}")
    def get_settlement(
        request: Request, ledger_id: UUID, settlement_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.get(meta, token, ledger_id, settlement_id))

    @router.post("/ledgers/{ledger_id}/settlements/{settlement_id}/payment-marks")
    def mark_paid(
        request: Request,
        ledger_id: UUID,
        settlement_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: SettlementActionInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.mark_paid(
                meta, token, epoch, ledger_id, settlement_id, body.expected_version
            ),
        )

    @router.post(
        "/ledgers/{ledger_id}/settlements/{settlement_id}/receipt-confirmations"
    )
    def confirm_receipt(
        request: Request,
        ledger_id: UUID,
        settlement_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: ReceiptConfirmationInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.confirm_receipt(
                meta,
                token,
                epoch,
                ledger_id,
                settlement_id,
                body.expected_version,
                body.expected_payment_round,
            ),
        )

    @router.post("/ledgers/{ledger_id}/settlements/{settlement_id}/nonreceipt-reports")
    def report_not_received(
        request: Request,
        ledger_id: UUID,
        settlement_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: NotReceivedInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.report_not_received(
                meta,
                token,
                epoch,
                ledger_id,
                settlement_id,
                body.expected_version,
                body.expected_payment_round,
                body.reason,
            ),
        )

    @router.post(
        "/ledgers/{ledger_id}/settlements/{settlement_id}/cancellation-requests"
    )
    def request_cancellation(
        request: Request,
        ledger_id: UUID,
        settlement_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        key: IdempotencyKey,
        body: SettlementRequestInput,
    ) -> JSONResponse:
        meta = info(request)
        payload, replayed = service.request_cancellation(
            meta, token, epoch, ledger_id, settlement_id, key, body.reason
        )
        return success(
            meta,
            payload,
            status=201,
            location=f"{PREFIX}/ledgers/{ledger_id}/settlement-requests/{payload['id']}",
            replayed=replayed,
        )

    @router.post(
        "/ledgers/{ledger_id}/settlements/{settlement_id}"
        "/payment-mark-revocation-requests"
    )
    def request_revocation(
        request: Request,
        ledger_id: UUID,
        settlement_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        key: IdempotencyKey,
        body: SettlementRequestInput,
    ) -> JSONResponse:
        meta = info(request)
        payload, replayed = service.request_revocation(
            meta, token, epoch, ledger_id, settlement_id, key, body.reason
        )
        return success(
            meta,
            payload,
            status=201,
            location=f"{PREFIX}/ledgers/{ledger_id}/settlement-requests/{payload['id']}",
            replayed=replayed,
        )

    @router.get("/ledgers/{ledger_id}/settlement-requests")
    def list_requests(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[SettlementRequestListInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.list_requests(
                meta, token, ledger_id, RequestQuery(**filters.model_dump())
            ),
        )

    @router.get("/ledgers/{ledger_id}/settlement-requests/{request_id}")
    def get_request(
        request: Request, ledger_id: UUID, request_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.get_request(meta, token, ledger_id, request_id))

    @router.post("/ledgers/{ledger_id}/settlement-requests/{request_id}/decisions")
    def decide_request(
        request: Request,
        ledger_id: UUID,
        request_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: SettlementDecisionInput,
    ) -> JSONResponse:
        meta = info(request)
        outcome = service.decide(
            meta,
            token,
            epoch,
            ledger_id,
            request_id,
            Decision(
                body.expected_request_version,
                body.expected_settlement_version,
                body.approve,
                body.reason,
            ),
        )
        if outcome is None:
            # The application transaction already committed the closure.
            raise DomainError("SETTLEMENT_REQUEST_NOT_APPLICABLE")
        return success(meta, outcome)

    @router.get("/ledgers/{ledger_id}/settlements/{settlement_id}/events")
    def list_events(
        request: Request, ledger_id: UUID, settlement_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.events(meta, token, ledger_id, settlement_id))

    @router.post("/ledgers/{ledger_id}/settlements/{settlement_id}/correction-notes")
    def append_note(
        request: Request,
        ledger_id: UUID,
        settlement_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: SettlementNoteInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.append_note(
                meta,
                token,
                epoch,
                ledger_id,
                settlement_id,
                body.expected_version,
                body.reason,
            ),
        )

    return router
