"""Amount corrections that adjust an approved ordinary record in place."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from fractions import Fraction
from uuid import UUID

from .errors import DomainError, invalid
from .money import MAX_CENTS
from .records import (
    ConfirmationStatus,
    EntryType,
    LedgerAccess,
    LedgerRole,
    RecordEvent,
    RecordEventType,
    RecordStatus,
    ReviewDecision,
)
from .split import Allocation, allocate_by_weight


@dataclass(frozen=True, slots=True)
class CorrectionContent:
    entry_type: EntryType
    target_amount_cents: int
    base_effective_amount_cents: int
    delta_cents: int
    reason: str
    category_code: str
    occurred_at: datetime
    note: str | None = None
    allocations: tuple[Allocation, ...] = ()

    def __post_init__(self) -> None:
        if type(self.target_amount_cents) is not int or not (
            0 <= self.target_amount_cents <= MAX_CENTS
        ):
            raise invalid("target_amount")
        if type(self.base_effective_amount_cents) is not int or not (
            0 <= self.base_effective_amount_cents <= MAX_CENTS
        ):
            raise invalid("expected_adjustment_version")
        if (
            self.delta_cents
            != self.target_amount_cents - self.base_effective_amount_cents
        ):
            raise invalid("target_amount")
        if self.delta_cents == 0:
            raise invalid("target_amount", reason="ZERO_CORRECTION")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise invalid("correction_reason")
        if len(self.reason) > 500:
            raise invalid("correction_reason")
        if self.occurred_at.utcoffset() is None:
            raise invalid("occurred_at")
        object.__setattr__(self, "occurred_at", self.occurred_at.astimezone(UTC))
        if self.note is not None and len(self.note) > 1000:
            raise invalid("note")
        amounts = [item.amount_cents for item in self.allocations]
        if any(amount < 0 for amount in amounts):
            raise invalid("target_amount")
        if self.entry_type is EntryType.EXPENSE:
            if sum(amounts) != self.target_amount_cents:
                raise invalid("target_amount", reason="SPLIT_TOTAL_MISMATCH")
        elif self.allocations:
            raise invalid("target_amount")


def compute_correction(
    *,
    entry_type: EntryType,
    target_amount_cents: int,
    base_effective_amount_cents: int,
    reason: str,
    category_code: str,
    occurred_at: datetime,
    note: str | None,
    weights: dict[UUID, Fraction],
) -> CorrectionContent:
    allocations: tuple[Allocation, ...] = ()
    if entry_type is EntryType.EXPENSE:
        if not weights:
            raise invalid("target_amount")
        allocations = allocate_by_weight(target_amount_cents, weights)
    return CorrectionContent(
        entry_type=entry_type,
        target_amount_cents=target_amount_cents,
        base_effective_amount_cents=base_effective_amount_cents,
        delta_cents=target_amount_cents - base_effective_amount_cents,
        reason=reason,
        category_code=category_code,
        occurred_at=occurred_at,
        note=note,
        allocations=allocations,
    )


@dataclass(frozen=True, slots=True)
class Correction:
    id: UUID
    ledger_id: UUID
    root_record_id: UUID
    submitted_by_user_id: UUID
    content: CorrectionContent
    status: RecordStatus = RecordStatus.PENDING_REVIEW
    version: int = 1
    content_version: int = 1
    confirmation_status: ConfirmationStatus = ConfirmationStatus.NOT_REQUIRED
    confirmed_content_version: int | None = None

    def _check_version(self, expected_version: int) -> None:
        if expected_version != self.version:
            raise DomainError("VERSION_CONFLICT", field="expected_version")

    def _check_content_version(self, expected_content_version: int) -> None:
        if expected_content_version != self.content_version:
            raise DomainError("VERSION_CONFLICT", field="expected_content_version")

    def _require_pending(self) -> None:
        if self.status is not RecordStatus.PENDING_REVIEW:
            raise DomainError("RECORD_STATE_CONFLICT")

    def _change(
        self,
        updated: "Correction",
        access: LedgerAccess,
        event_type: RecordEventType,
        *,
        reason: str | None = None,
        is_self_review: bool = False,
    ) -> "CorrectionChange":
        event = RecordEvent(
            type=event_type,
            actor_user_id=access.user_id,
            status_before=self.status,
            status_after=updated.status,
            version=updated.version,
            content_version=updated.content_version,
            reason=reason,
            is_self_review=is_self_review,
        )
        snapshot = (
            updated.content if updated.content_version != self.content_version else None
        )
        return CorrectionChange(updated, event, snapshot)

    def revise(
        self,
        access: LedgerAccess,
        expected_version: int,
        content: CorrectionContent,
    ) -> "CorrectionChange":
        access.require_write(self.ledger_id)
        edited_by_submitter = access.user_id == self.submitted_by_user_id
        if not edited_by_submitter and access.role is not LedgerRole.ADMIN:
            raise DomainError("FORBIDDEN")
        self._check_version(expected_version)
        self._require_pending()
        if content == self.content:
            return CorrectionChange(self)
        confirmation = self.confirmation_status
        if (
            not edited_by_submitter
            or confirmation is not ConfirmationStatus.NOT_REQUIRED
        ):
            confirmation = ConfirmationStatus.REQUIRED
        updated = replace(
            self,
            content=content,
            version=self.version + 1,
            content_version=self.content_version + 1,
            confirmation_status=confirmation,
            confirmed_content_version=None,
        )
        return self._change(updated, access, RecordEventType.CONTENT_EDITED)

    def confirm_content(
        self,
        access: LedgerAccess,
        expected_version: int,
        expected_content_version: int,
    ) -> "CorrectionChange":
        access.require_write(self.ledger_id)
        if access.user_id != self.submitted_by_user_id:
            raise DomainError("FORBIDDEN")
        self._check_version(expected_version)
        self._check_content_version(expected_content_version)
        self._require_pending()
        if self.confirmation_status is not ConfirmationStatus.REQUIRED:
            raise DomainError("RECORD_STATE_CONFLICT")
        updated = replace(
            self,
            version=self.version + 1,
            confirmation_status=ConfirmationStatus.CONFIRMED,
            confirmed_content_version=self.content_version,
        )
        return self._change(updated, access, RecordEventType.CONTENT_CONFIRMED)

    def review(
        self,
        access: LedgerAccess,
        expected_version: int,
        expected_content_version: int,
        decision: ReviewDecision,
        *,
        reason: str | None = None,
    ) -> "CorrectionChange":
        access.require_write(self.ledger_id, admin=True)
        self._check_version(expected_version)
        self._check_content_version(expected_content_version)
        self._require_pending()
        if decision is ReviewDecision.APPROVE:
            if reason is not None:
                raise invalid("reason")
            confirmed = (
                self.confirmation_status is ConfirmationStatus.CONFIRMED
                and self.confirmed_content_version == self.content_version
            )
            if (
                self.confirmation_status is not ConfirmationStatus.NOT_REQUIRED
                and not confirmed
            ):
                raise DomainError("RECORD_CONFIRMATION_REQUIRED")
            status, event_type = RecordStatus.APPROVED, RecordEventType.APPROVED
        elif decision is ReviewDecision.REJECT:
            if reason is None or len(reason) > 500 or not reason.strip():
                raise invalid("reason")
            status, event_type = RecordStatus.REJECTED, RecordEventType.REJECTED
        else:
            raise invalid("decision")
        updated = replace(self, status=status, version=self.version + 1)
        return self._change(
            updated,
            access,
            event_type,
            reason=reason,
            is_self_review=access.user_id == self.submitted_by_user_id,
        )

    def withdraw(
        self, access: LedgerAccess, expected_version: int
    ) -> "CorrectionChange":
        access.require_write(self.ledger_id)
        if access.user_id != self.submitted_by_user_id:
            raise DomainError("FORBIDDEN")
        self._check_version(expected_version)
        self._require_pending()
        updated = replace(self, status=RecordStatus.WITHDRAWN, version=self.version + 1)
        return self._change(updated, access, RecordEventType.WITHDRAWN)

    def resubmit(
        self,
        access: LedgerAccess,
        expected_version: int,
        content: CorrectionContent,
    ) -> "CorrectionChange":
        access.require_write(self.ledger_id)
        if access.user_id != self.submitted_by_user_id:
            raise DomainError("FORBIDDEN")
        self._check_version(expected_version)
        if self.status not in (RecordStatus.REJECTED, RecordStatus.WITHDRAWN):
            raise DomainError("RECORD_STATE_CONFLICT")
        updated = replace(
            self,
            content=content,
            status=RecordStatus.PENDING_REVIEW,
            version=self.version + 1,
            content_version=self.content_version + 1,
            confirmation_status=ConfirmationStatus.NOT_REQUIRED,
            confirmed_content_version=None,
        )
        return self._change(updated, access, RecordEventType.RESUBMITTED)


@dataclass(frozen=True, slots=True)
class CorrectionChange:
    record: Correction
    event: RecordEvent | None = None
    snapshot: CorrectionContent | None = None


def submit_correction(
    correction_id: UUID,
    access: LedgerAccess,
    root_record_id: UUID,
    content: CorrectionContent,
) -> CorrectionChange:
    access.require_write(access.ledger_id)
    correction = Correction(
        correction_id, access.ledger_id, root_record_id, access.user_id, content
    )
    event = RecordEvent(
        type=RecordEventType.SUBMITTED,
        actor_user_id=access.user_id,
        status_before=None,
        status_after=correction.status,
        version=correction.version,
        content_version=correction.content_version,
    )
    return CorrectionChange(correction, event, content)
