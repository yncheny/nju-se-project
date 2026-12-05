"""HTTP routes for ordinary records, splits and record history."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from shared_ledger.application.records import (
    CorrectionCommand,
    CorrectionResubmission,
    RecordCommand,
    RecordEdit,
    RecordQuery,
    RecordService,
    SplitSpec,
)
from shared_ledger.domain.errors import invalid
from shared_ledger.domain.records import EntryType, ReviewDecision
from shared_ledger.domain.split import SplitMember, SplitMode

from .dependencies import PREFIX, BearerToken, BusinessEpoch, IdempotencyKey, info
from .responses import success
from .schemas import (
    CorrectionInput,
    RecordConfirmInput,
    RecordEditInput,
    RecordInput,
    RecordListInput,
    RecordReviewInput,
    RecordVoidInput,
    ResubmitInput,
    SplitInput,
    SplitPreviewInput,
    VersionInput,
)


def _split_spec(payload: SplitInput | None) -> SplitSpec | None:
    if payload is None:
        return None
    try:
        members = tuple(
            SplitMember(member.user_id, member.value_for(payload.mode))
            for member in payload.members
        )
    except ValueError:
        raise invalid("split.members") from None
    return SplitSpec(SplitMode(payload.mode), members)


def _command(body: RecordInput) -> RecordCommand:
    return RecordCommand(
        EntryType(body.entry_type),
        body.amount,
        body.category_code,
        body.occurred_at,
        body.note,
        _split_spec(body.split),
    )


def _resubmit_command(body: ResubmitInput) -> RecordCommand | CorrectionResubmission:
    if body.target_amount is not None or body.correction_reason is not None:
        if (
            body.target_amount is None
            or body.correction_reason is None
            or body.expected_root_version is None
            or body.expected_adjustment_version is None
        ):
            raise invalid("target_amount")
        return CorrectionResubmission(
            body.expected_version,
            body.expected_root_version,
            body.expected_adjustment_version,
            body.target_amount,
            body.correction_reason,
        )
    if (
        body.entry_type is None
        or body.amount is None
        or body.category_code is None
        or body.occurred_at is None
    ):
        raise invalid("entry_type")
    return RecordCommand(
        EntryType(body.entry_type),
        body.amount,
        body.category_code,
        body.occurred_at,
        body.note,
        _split_spec(body.split),
    )


def _correction_command(body: CorrectionInput) -> CorrectionCommand:
    return CorrectionCommand(
        body.expected_root_version,
        body.expected_adjustment_version,
        body.target_amount,
        body.correction_reason,
    )


def create_record_router(service: RecordService) -> APIRouter:
    router = APIRouter()

    @router.get("/ledgers/{ledger_id}/record-categories")
    def list_categories(
        request: Request, ledger_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        items = service.categories(meta, token, ledger_id)
        return success(
            meta,
            {
                "items": items,
                "page": 1,
                "page_size": len(items),
                "total": len(items),
                "has_next": False,
            },
        )

    @router.post("/ledgers/{ledger_id}/records", status_code=201)
    def submit_record(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        key: IdempotencyKey,
        body: RecordInput,
    ) -> JSONResponse:
        meta = info(request)
        detail, replayed = service.submit(
            meta, token, epoch, ledger_id, key, _command(body)
        )
        return success(
            meta,
            detail,
            status=201,
            location=f"{PREFIX}/ledgers/{ledger_id}/records/{detail['id']}",
            replayed=replayed,
        )

    @router.get("/ledgers/{ledger_id}/records")
    def list_records(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        filters: Annotated[RecordListInput, Query()],
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.list(meta, token, ledger_id, RecordQuery(**filters.model_dump())),
        )

    @router.get("/ledgers/{ledger_id}/records/{record_id}")
    def get_record(
        request: Request, ledger_id: UUID, record_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.get(meta, token, ledger_id, record_id))

    @router.patch("/ledgers/{ledger_id}/records/{record_id}")
    def edit_record(
        request: Request,
        ledger_id: UUID,
        record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: RecordEditInput,
    ) -> JSONResponse:
        meta = info(request)
        changes = body.model_dump(exclude_unset=True)
        expected_version = changes.pop("expected_version")
        return success(
            meta,
            service.edit(
                meta,
                token,
                epoch,
                ledger_id,
                record_id,
                RecordEdit(expected_version, changes),
            ),
        )

    @router.get("/ledgers/{ledger_id}/records/{record_id}/change-review")
    def get_change_review(
        request: Request, ledger_id: UUID, record_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.change_review(meta, token, ledger_id, record_id))

    @router.post("/ledgers/{ledger_id}/records/{record_id}/confirmations")
    def confirm_record_change(
        request: Request,
        ledger_id: UUID,
        record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: RecordConfirmInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.confirm(
                meta,
                token,
                epoch,
                ledger_id,
                record_id,
                body.expected_version,
                body.expected_content_version,
            ),
        )

    @router.post("/ledgers/{ledger_id}/records/{record_id}/reviews")
    def review_record(
        request: Request,
        ledger_id: UUID,
        record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: RecordReviewInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.review(
                meta,
                token,
                epoch,
                ledger_id,
                record_id,
                body.expected_version,
                body.expected_content_version,
                ReviewDecision(body.decision),
                body.reason,
            ),
        )

    @router.post("/ledgers/{ledger_id}/records/{record_id}/withdrawals")
    def withdraw_record(
        request: Request,
        ledger_id: UUID,
        record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: VersionInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.withdraw(
                meta,
                token,
                epoch,
                ledger_id,
                record_id,
                body.expected_version,
            ),
        )

    @router.post("/ledgers/{ledger_id}/records/{record_id}/resubmissions")
    def resubmit_record(
        request: Request,
        ledger_id: UUID,
        record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: ResubmitInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.resubmit(
                meta,
                token,
                epoch,
                ledger_id,
                record_id,
                body.expected_version,
                _resubmit_command(body),
            ),
        )

    @router.post("/ledgers/{ledger_id}/records/{record_id}/voidings")
    def void_record(
        request: Request,
        ledger_id: UUID,
        record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: RecordVoidInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.void(
                meta,
                token,
                epoch,
                ledger_id,
                record_id,
                body.expected_version,
                body.reason,
            ),
        )

    @router.get("/ledgers/{ledger_id}/records/{record_id}/split")
    def get_split(
        request: Request, ledger_id: UUID, record_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.get_split(meta, token, ledger_id, record_id))

    @router.post("/ledgers/{ledger_id}/split-previews")
    def preview_split(
        request: Request,
        ledger_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: SplitPreviewInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.preview_split(
                meta,
                token,
                epoch,
                ledger_id,
                body.amount,
                _split_spec(body.split),
            ),
        )

    @router.get("/ledgers/{ledger_id}/records/{record_id}/events")
    def list_record_events(
        request: Request, ledger_id: UUID, record_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.events(meta, token, ledger_id, record_id))

    @router.get("/ledgers/{ledger_id}/records/{record_id}/source")
    def get_record_source(
        request: Request, ledger_id: UUID, record_id: UUID, token: BearerToken
    ) -> JSONResponse:
        meta = info(request)
        return success(meta, service.source(meta, token, ledger_id, record_id))

    @router.post(
        "/ledgers/{ledger_id}/records/{root_record_id}/corrections", status_code=201
    )
    def submit_correction(
        request: Request,
        ledger_id: UUID,
        root_record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        key: IdempotencyKey,
        body: CorrectionInput,
    ) -> JSONResponse:
        meta = info(request)
        detail, replayed = service.submit_correction(
            meta,
            token,
            epoch,
            ledger_id,
            root_record_id,
            key,
            _correction_command(body),
        )
        return success(
            meta,
            detail,
            status=201,
            location=f"{PREFIX}/ledgers/{ledger_id}/records/{detail['id']}",
            replayed=replayed,
        )

    @router.post("/ledgers/{ledger_id}/records/{root_record_id}/correction-previews")
    def preview_correction(
        request: Request,
        ledger_id: UUID,
        root_record_id: UUID,
        token: BearerToken,
        epoch: BusinessEpoch,
        body: CorrectionInput,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.preview_correction(
                meta, token, epoch, ledger_id, root_record_id, _correction_command(body)
            ),
        )

    @router.get("/ledgers/{ledger_id}/record-submissions/{submission_key}")
    def get_submission_receipt(
        request: Request,
        ledger_id: UUID,
        submission_key: UUID,
        token: BearerToken,
    ) -> JSONResponse:
        meta = info(request)
        return success(
            meta,
            service.submission_receipt(meta, token, ledger_id, submission_key),
        )

    return router
