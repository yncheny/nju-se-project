from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest

from shared_ledger.domain.errors import DomainError
from shared_ledger.domain.records import (
    ConfirmationStatus,
    EntryType,
    LedgerAccess,
    LedgerRole,
    RecordContent,
    RecordEventType,
    RecordStatus,
    ReviewDecision,
    submit_record,
)
from shared_ledger.domain.split import SplitMember, SplitMode, calculate_split

LEDGER = UUID(int=10)
RECORD = UUID(int=11)
AUTHOR = LedgerAccess(LEDGER, UUID(int=1), LedgerRole.MEMBER, is_open=True)
ADMIN = LedgerAccess(LEDGER, UUID(int=2), LedgerRole.ADMIN, is_open=True)
MEMBERS = frozenset({AUTHOR.user_id, ADMIN.user_id})
OCCURRED_AT = datetime(2026, 11, 19, 12, tzinfo=timezone(timedelta(hours=8)))


@pytest.fixture
def content():
    members = (SplitMember(AUTHOR.user_id), SplitMember(ADMIN.user_id))
    split = calculate_split(100, SplitMode.EQUAL, members, AUTHOR.user_id)
    return RecordContent(
        EntryType.EXPENSE, 100, "EXPENSE_FOOD", OCCURRED_AT, split=split
    )


@pytest.fixture
def pending(content):
    return submit_record(RECORD, AUTHOR, content, MEMBERS).record


def test_submit_starts_pending_with_snapshot_and_payer(content):
    result = submit_record(RECORD, AUTHOR, content, MEMBERS)
    record = result.record
    assert record.status is RecordStatus.PENDING_REVIEW
    assert record.confirmation_status is ConfirmationStatus.NOT_REQUIRED
    assert (record.version, record.content_version) == (1, 1)
    assert record.payer_user_id == AUTHOR.user_id
    assert record.content.occurred_at == datetime(2026, 11, 19, 4, tzinfo=UTC)
    assert record.content.occurred_at.tzinfo is UTC
    assert result.snapshot == content
    assert result.event.type is RecordEventType.SUBMITTED
    assert result.event.status_before is None


def test_authority_does_not_bypass_the_ledger_boundary(pending):
    outside = replace(ADMIN, ledger_id=UUID(int=20))
    with pytest.raises(DomainError, match="RESOURCE_NOT_FOUND"):
        pending.review(outside, 1, 1, ReviewDecision.APPROVE, MEMBERS)
    with pytest.raises(DomainError, match="RESOURCE_NOT_FOUND"):
        pending.review(replace(ADMIN, role=None), 1, 1, ReviewDecision.APPROVE, MEMBERS)
    with pytest.raises(DomainError, match="LEDGER_CLOSED"):
        pending.withdraw(replace(AUTHOR, is_open=False), 1)
    with pytest.raises(DomainError, match="FORBIDDEN"):
        pending.review(AUTHOR, 1, 1, ReviewDecision.APPROVE, MEMBERS)
    with pytest.raises(DomainError, match="FORBIDDEN"):
        pending.withdraw(ADMIN, 1)


def test_approve_rechecks_participants_and_does_not_create_content_version(pending):
    with pytest.raises(DomainError, match="VALIDATION_ERROR") as exc:
        pending.review(ADMIN, 1, 1, ReviewDecision.APPROVE, {ADMIN.user_id})
    assert exc.value.reason == "INVALID_PARTICIPANT"

    result = pending.review(ADMIN, 1, 1, ReviewDecision.APPROVE, MEMBERS)
    assert result.record.status is RecordStatus.APPROVED
    assert (result.record.version, result.record.content_version) == (2, 1)
    assert result.snapshot is None
    assert result.event.type is RecordEventType.APPROVED
    assert not result.event.is_self_review

    with pytest.raises(DomainError, match="VERSION_CONFLICT"):
        result.record.review(ADMIN, 1, 1, ReviewDecision.APPROVE, MEMBERS)
    with pytest.raises(DomainError, match="RECORD_STATE_CONFLICT"):
        result.record.revise_content(ADMIN, 2, pending.content, MEMBERS)
    assert pending.status is RecordStatus.PENDING_REVIEW


def test_admin_edit_requires_confirmation_of_the_current_content(pending):
    content = replace(pending.content, note="管理员修订")
    edited = pending.revise_content(ADMIN, 1, content, MEMBERS).record
    assert edited.confirmation_status is ConfirmationStatus.REQUIRED
    assert (edited.version, edited.content_version) == (2, 2)

    with pytest.raises(DomainError, match="RECORD_CONFIRMATION_REQUIRED"):
        edited.review(ADMIN, 2, 2, ReviewDecision.APPROVE, MEMBERS)
    with pytest.raises(DomainError, match="FORBIDDEN"):
        edited.confirm_content(ADMIN, 2, 2)
    with pytest.raises(DomainError, match="VERSION_CONFLICT") as exc:
        edited.confirm_content(AUTHOR, 2, 1)
    assert exc.value.field == "expected_content_version"

    confirmed = edited.confirm_content(AUTHOR, 2, 2)
    assert confirmed.record.status is RecordStatus.PENDING_REVIEW
    assert confirmed.record.confirmation_status is ConfirmationStatus.CONFIRMED
    assert confirmed.record.confirmed_content_version == 2
    assert confirmed.snapshot is None
    assert (confirmed.record.version, confirmed.record.content_version) == (3, 2)
    approved = confirmed.record.review(ADMIN, 3, 2, ReviewDecision.APPROVE, MEMBERS)
    assert approved.record.status is RecordStatus.APPROVED


def test_author_edit_after_confirmation_requires_new_confirmation(pending):
    content = replace(pending.content, note="管理员修订")
    edited = pending.revise_content(ADMIN, 1, content, MEMBERS).record
    confirmed = edited.confirm_content(AUTHOR, 2, 2).record
    content = replace(content, note="提交人进一步修订")
    result = confirmed.revise_content(AUTHOR, 3, content, MEMBERS)
    assert result.record.confirmation_status is ConfirmationStatus.REQUIRED
    assert result.record.confirmed_content_version is None
    assert result.snapshot == content
    assert result.record.content_version == 3


def test_equivalent_edit_has_no_history_but_still_checks_version(pending):
    equivalent = replace(pending.content, occurred_at=OCCURRED_AT)
    result = pending.revise_content(ADMIN, 1, equivalent, MEMBERS)
    assert result.record == pending
    assert result.event is None
    assert result.snapshot is None
    with pytest.raises(DomainError, match="VERSION_CONFLICT"):
        pending.revise_content(ADMIN, 2, equivalent, MEMBERS)


def test_reject_then_resubmit_keeps_logical_id_and_new_snapshot(pending):
    edited = pending.revise_content(
        ADMIN, 1, replace(pending.content, note="待确认修改"), MEMBERS
    ).record
    with pytest.raises(DomainError, match="VALIDATION_ERROR"):
        edited.review(ADMIN, 2, 2, ReviewDecision.REJECT, MEMBERS, reason="  ")
    rejected = edited.review(
        ADMIN, 2, 2, ReviewDecision.REJECT, MEMBERS, reason="缺少凭证"
    )
    assert rejected.event.reason == "缺少凭证"
    assert rejected.record.status is RecordStatus.REJECTED
    with pytest.raises(DomainError, match="FORBIDDEN"):
        rejected.record.resubmit(ADMIN, 3, edited.content, MEMBERS)

    result = rejected.record.resubmit(AUTHOR, 3, edited.content, MEMBERS)
    assert result.record.id == RECORD
    assert result.record.status is RecordStatus.PENDING_REVIEW
    assert (result.record.version, result.record.content_version) == (4, 3)
    assert result.record.confirmation_status is ConfirmationStatus.NOT_REQUIRED
    assert result.event.type is RecordEventType.RESUBMITTED
    assert result.snapshot == edited.content


def test_author_can_withdraw_pending_and_resubmit(pending):
    withdrawn = pending.withdraw(AUTHOR, 1)
    assert withdrawn.record.status is RecordStatus.WITHDRAWN
    assert withdrawn.event.type is RecordEventType.WITHDRAWN
    assert withdrawn.snapshot is None
    result = withdrawn.record.resubmit(AUTHOR, 2, pending.content, MEMBERS)
    assert result.record.id == withdrawn.record.id
    assert result.snapshot == pending.content


def test_income_has_no_payer_and_self_review_is_explicit():
    content = RecordContent(EntryType.INCOME, 100, "INCOME_OTHER", OCCURRED_AT)
    result = submit_record(RECORD, ADMIN, content, MEMBERS)
    assert result.record.payer_user_id is None
    reviewed = result.record.review(ADMIN, 1, 1, ReviewDecision.APPROVE, MEMBERS)
    assert reviewed.event.is_self_review


def test_mismatched_category_time_and_split_are_rejected(content):
    for changes, field in (
        ({"category_code": "INCOME_OTHER"}, "category_code"),
        ({"occurred_at": OCCURRED_AT.replace(tzinfo=None)}, "occurred_at"),
        ({"split": None}, "split"),
    ):
        with pytest.raises(DomainError, match="VALIDATION_ERROR") as exc:
            replace(content, **changes)
        assert exc.value.field == field

    mismatched = replace(content, amount_cents=101)
    with pytest.raises(DomainError, match="VALIDATION_ERROR") as exc:
        submit_record(RECORD, AUTHOR, mismatched, MEMBERS)
    assert exc.value.reason == "SPLIT_TOTAL_MISMATCH"
