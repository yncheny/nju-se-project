"""Ordinary record state transitions from the Lab 2 ledger design."""

from __future__ import annotations

from collections.abc import Set
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID

from .categories import CATEGORY_LABELS
from .errors import DomainError, invalid
from .money import MAX_CENTS
from .split import Split


class EntryType(StrEnum):
    EXPENSE = "EXPENSE"
    INCOME = "INCOME"


class RecordStatus(StrEnum):
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    WITHDRAWN = "WITHDRAWN"
    VOIDED = "VOIDED"


class ConfirmationStatus(StrEnum):
    NOT_REQUIRED = "NOT_REQUIRED"
    REQUIRED = "REQUIRED"
    CONFIRMED = "CONFIRMED"


class LedgerRole(StrEnum):
    ADMIN = "ADMIN"
    MEMBER = "MEMBER"


class ReviewDecision(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"


class RecordEventType(StrEnum):
    SUBMITTED = "SUBMITTED"
    CONTENT_EDITED = "CONTENT_EDITED"
    CONTENT_CONFIRMED = "CONTENT_CONFIRMED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    WITHDRAWN = "WITHDRAWN"
    RESUBMITTED = "RESUBMITTED"
    VOIDED = "VOIDED"


@dataclass(frozen=True, slots=True)
class LedgerAccess:
    """Current ledger access, resolved by the use case, never from the request."""

    ledger_id: UUID
    user_id: UUID
    role: LedgerRole | None
    is_open: bool

    def require_write(self, ledger_id: UUID, *, admin: bool = False) -> None:
        if self.ledger_id != ledger_id or self.role is None:
            raise DomainError("RESOURCE_NOT_FOUND")
        if admin and self.role is not LedgerRole.ADMIN:
            raise DomainError("FORBIDDEN")
        if not self.is_open:
            raise DomainError("LEDGER_CLOSED")


@dataclass(frozen=True, slots=True)
class RecordContent:
    entry_type: EntryType
    amount_cents: int
    category_code: str
    occurred_at: datetime
    note: str | None = None
    split: Split | None = None

    def __post_init__(self) -> None:
        if type(self.amount_cents) is not int or not 0 < self.amount_cents <= MAX_CENTS:
            raise invalid("amount")
        if not isinstance(self.entry_type, EntryType):
            raise invalid("entry_type")
        if self.category_code not in CATEGORY_LABELS[self.entry_type]:
            raise invalid("category_code")
        if self.occurred_at.utcoffset() is None:
            raise invalid("occurred_at")
        try:
            occurred_at = self.occurred_at.astimezone(UTC)
        except OverflowError as exc:
            raise invalid("occurred_at") from exc
        object.__setattr__(self, "occurred_at", occurred_at)
        if self.note is not None and len(self.note) > 1000:
            raise invalid("note")
        if (self.entry_type is EntryType.EXPENSE) != (self.split is not None):
            raise invalid("split")

    def require_current_split_members(
        self, submitter: UUID, eligible_members: Set[UUID]
    ) -> None:
        if self.split is None:
            return
        allocations = self.split.allocations
        participants = {allocation.user_id for allocation in allocations}
        if submitter not in participants or len(participants) != len(allocations):
            raise invalid("split.members", reason="INVALID_PARTICIPANT")
        amounts = [allocation.amount_cents for allocation in allocations]
        if any(amount < 0 for amount in amounts) or sum(amounts) != self.amount_cents:
            raise invalid("split.members", reason="SPLIT_TOTAL_MISMATCH")
        if not participants <= eligible_members:
            raise invalid("split.members", reason="INVALID_PARTICIPANT")


@dataclass(frozen=True, slots=True)
class Record:
    id: UUID
    ledger_id: UUID
    submitted_by_user_id: UUID
    content: RecordContent
    status: RecordStatus = RecordStatus.PENDING_REVIEW
    version: int = 1
    content_version: int = 1
    confirmation_status: ConfirmationStatus = ConfirmationStatus.NOT_REQUIRED
    confirmed_content_version: int | None = None

    @property
    def payer_user_id(self) -> UUID | None:
        if self.content.entry_type is EntryType.EXPENSE:
            return self.submitted_by_user_id
        return None

    def _check_version(self, expected_version: int) -> None:
        if expected_version != self.version:
            raise DomainError("VERSION_CONFLICT", field="expected_version")

    def _check_content_version(self, expected_content_version: int) -> None:
        if expected_content_version != self.content_version:
            raise DomainError("VERSION_CONFLICT", field="expected_content_version")

    def _require_pending(self) -> None:
        if self.status is not RecordStatus.PENDING_REVIEW:
            raise DomainError("RECORD_STATE_CONFLICT")

    def _require_submitter(self, access: LedgerAccess) -> None:
        if access.user_id != self.submitted_by_user_id:
            raise DomainError("FORBIDDEN")

    def _change(
        self,
        updated: Record,
        access: LedgerAccess,
        event_type: RecordEventType,
        *,
        reason: str | None = None,
        is_self_review: bool = False,
    ) -> RecordChange:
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
        return RecordChange(updated, event, snapshot)

    def revise_content(
        self,
        access: LedgerAccess,
        expected_version: int,
        content: RecordContent,
        eligible_members: Set[UUID],
    ) -> RecordChange:
        access.require_write(self.ledger_id)
        edited_by_submitter = access.user_id == self.submitted_by_user_id
        if not edited_by_submitter and access.role is not LedgerRole.ADMIN:
            raise DomainError("FORBIDDEN")
        self._check_version(expected_version)
        self._require_pending()
        if content == self.content:
            return RecordChange(self)
        content.require_current_split_members(
            self.submitted_by_user_id, eligible_members
        )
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
    ) -> RecordChange:
        access.require_write(self.ledger_id)
        self._require_submitter(access)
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
        eligible_members: Set[UUID],
        *,
        reason: str | None = None,
    ) -> RecordChange:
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
            needs_confirmation = (
                self.confirmation_status is not ConfirmationStatus.NOT_REQUIRED
            )
            if needs_confirmation and not confirmed:
                raise DomainError("RECORD_CONFIRMATION_REQUIRED")
            self.content.require_current_split_members(
                self.submitted_by_user_id, eligible_members
            )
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

    def void(
        self,
        access: LedgerAccess,
        expected_version: int,
        *,
        reason: str | None,
    ) -> RecordChange:
        access.require_write(self.ledger_id, admin=True)
        self._check_version(expected_version)
        if self.status is not RecordStatus.APPROVED:
            raise DomainError("RECORD_STATE_CONFLICT")
        if reason is None or len(reason) > 500 or not reason.strip():
            raise invalid("reason")
        updated = replace(self, status=RecordStatus.VOIDED, version=self.version + 1)
        return self._change(updated, access, RecordEventType.VOIDED, reason=reason)

    def withdraw(self, access: LedgerAccess, expected_version: int) -> RecordChange:
        access.require_write(self.ledger_id)
        self._require_submitter(access)
        self._check_version(expected_version)
        self._require_pending()
        updated = replace(self, status=RecordStatus.WITHDRAWN, version=self.version + 1)
        return self._change(updated, access, RecordEventType.WITHDRAWN)

    def resubmit(
        self,
        access: LedgerAccess,
        expected_version: int,
        content: RecordContent,
        eligible_members: Set[UUID],
    ) -> RecordChange:
        access.require_write(self.ledger_id)
        self._require_submitter(access)
        self._check_version(expected_version)
        if self.status not in (RecordStatus.REJECTED, RecordStatus.WITHDRAWN):
            raise DomainError("RECORD_STATE_CONFLICT")
        content.require_current_split_members(
            self.submitted_by_user_id, eligible_members
        )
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
class RecordEvent:
    type: RecordEventType
    actor_user_id: UUID
    status_before: RecordStatus | None
    status_after: RecordStatus
    version: int
    content_version: int
    reason: str | None = None
    is_self_review: bool = False


@dataclass(frozen=True, slots=True)
class RecordChange:
    """Result for the use case to persist together with its event and snapshot."""

    record: Record
    event: RecordEvent | None = None
    snapshot: RecordContent | None = None


def submit_record(
    record_id: UUID,
    access: LedgerAccess,
    content: RecordContent,
    eligible_members: Set[UUID],
) -> RecordChange:
    access.require_write(access.ledger_id)
    content.require_current_split_members(access.user_id, eligible_members)
    record = Record(record_id, access.ledger_id, access.user_id, content)
    event = RecordEvent(
        type=RecordEventType.SUBMITTED,
        actor_user_id=access.user_id,
        status_before=None,
        status_after=record.status,
        version=record.version,
        content_version=record.content_version,
    )
    return RecordChange(record, event, content)
