"""Ordinary record lifecycle: submit, review, correction basis and history."""

from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from shared_ledger.domain.categories import CATEGORY_CODES
from shared_ledger.domain.corrections import (
    Correction,
    CorrectionChange,
    CorrectionContent,
    compute_correction,
    submit_correction,
)
from shared_ledger.domain.errors import DomainError, invalid
from shared_ledger.domain.money import format_amount, parse_amount
from shared_ledger.domain.records import (
    ConfirmationStatus,
    EntryType,
    LedgerAccess,
    LedgerRole,
    Record,
    RecordChange,
    RecordContent,
    RecordEventType,
    RecordStatus,
    ReviewDecision,
    submit_record,
)
from shared_ledger.domain.split import (
    Allocation,
    Split,
    SplitMember,
    SplitMode,
    allocate_by_weight,
    calculate_split,
)
from shared_ledger.storage.models import (
    CreationReceipt,
    Membership,
    RecordContentVersion,
    SplitAllocation,
    User,
)
from shared_ledger.storage.models import (
    Record as RecordRow,
)
from shared_ledger.storage.models import (
    RecordEvent as RecordEventRow,
)
from shared_ledger.storage.models import (
    Settlement as SettlementRow,
)

from . import budgets
from .access import LedgerContext, load_context
from .access import authorize_ledger_write as _authorized_write
from .common import Creation, Payload, RequestInfo, fingerprint, now_utc, timestamp
from .identity import authorized


@dataclass(frozen=True, slots=True)
class SplitSpec:
    mode: SplitMode
    members: tuple[SplitMember, ...]


@dataclass(frozen=True, slots=True)
class RecordCommand:
    entry_type: EntryType
    amount: str
    category_code: str
    occurred_at: datetime
    note: str | None
    split: SplitSpec | None


@dataclass(frozen=True, slots=True)
class RecordEdit:
    expected_version: int
    changes: dict[str, object]


@dataclass(frozen=True, slots=True)
class CorrectionCommand:
    expected_root_version: int
    expected_adjustment_version: int
    target_amount: str
    correction_reason: str


@dataclass(frozen=True, slots=True)
class CorrectionResubmission:
    expected_version: int
    expected_root_version: int
    expected_adjustment_version: int
    target_amount: str
    correction_reason: str


@dataclass(frozen=True, slots=True)
class RecordQuery:
    page: int = 1
    page_size: int = 20
    kind: str | None = None
    entry_type: str | None = None
    status: str | None = None
    confirmation_status: str | None = None
    category_code: str | None = None
    root_record_id: UUID | None = None
    member_user_id: UUID | None = None
    member_relation: str = "ANY"
    occurred_from: datetime | None = None
    occurred_before: datetime | None = None
    amount_min: str | None = None
    amount_max: str | None = None
    q: str | None = None
    sort: str = "-occurred_at,-id"

    def order_by(self) -> tuple:
        allowed = {
            "occurred_at": RecordRow.occurred_at,
            "amount": RecordRow.amount_cents,
            "created_at": RecordRow.created_at,
            "id": RecordRow.id,
        }
        order = []
        used = set()
        for part in self.sort.split(","):
            key = part.removeprefix("-")
            if key not in allowed or key in used:
                raise invalid("sort")
            column = allowed[key]
            order.append(column.desc() if part.startswith("-") else column.asc())
            used.add(key)
        if "id" not in used:
            order.append(RecordRow.id.desc())
        return tuple(order)


def _access(context: LedgerContext, user: User) -> LedgerAccess:
    return LedgerAccess(
        context.ledger.id,
        user.id,
        LedgerRole(context.membership.role),
        context.ledger.status == "OPEN",
    )


def _eligible_members(db: Session, ledger_id: UUID) -> set[UUID]:
    return set(
        db.scalars(
            select(Membership.user_id)
            .join(User, User.id == Membership.user_id)
            .where(
                Membership.ledger_id == ledger_id,
                Membership.state == "ACTIVE",
                User.status == "ENABLED",
            )
        ).all()
    )


def _row(db: Session, ledger_id: UUID, record_id: UUID, *, lock: bool = False):
    statement = select(RecordRow).where(
        RecordRow.id == record_id, RecordRow.ledger_id == ledger_id
    )
    if lock:
        statement = statement.with_for_update()
    row = db.scalar(statement)
    if row is None:
        raise DomainError("RESOURCE_NOT_FOUND")
    return row


def _load_domain(db: Session, row: RecordRow) -> Record:
    allocations = db.scalars(
        select(SplitAllocation)
        .where(
            SplitAllocation.record_id == row.id,
            SplitAllocation.content_version == row.content_version,
        )
        .order_by(SplitAllocation.user_id)
    ).all()
    split = None
    if row.entry_type == "EXPENSE":
        assert row.split_mode is not None
        split = Split(
            SplitMode(row.split_mode),
            tuple(
                Allocation(
                    item.user_id,
                    Fraction(item.weight_numerator, item.weight_denominator),
                    item.amount_cents,
                    item.rounding_increment_cents,
                )
                for item in allocations
            ),
        )
    content = RecordContent(
        EntryType(row.entry_type),
        row.amount_cents,
        row.category_code,
        row.occurred_at,
        row.note,
        split,
    )
    return Record(
        row.id,
        row.ledger_id,
        row.submitted_by_user_id,
        content,
        RecordStatus(row.status),
        row.version,
        row.content_version,
        ConfirmationStatus(row.confirmation_status),
        row.confirmed_content_version,
    )


def _content_payload(content: RecordContent) -> Payload:
    payload = {
        "entry_type": content.entry_type.value,
        "amount_cents": content.amount_cents,
        "category_code": content.category_code,
        "occurred_at": content.occurred_at.isoformat(),
        "note": content.note,
        "split": None,
    }
    if content.split is not None:
        payload["split"] = {
            "mode": content.split.mode.value,
            "members": [
                {
                    "user_id": str(item.user_id),
                    "weight": {
                        "numerator": str(item.weight.numerator),
                        "denominator": str(item.weight.denominator),
                    },
                    "amount_cents": item.amount_cents,
                    "rounding_increment_cents": item.rounding_increment_cents,
                }
                for item in content.split.allocations
            ],
        }
    return payload


def _content_from_command(command: RecordCommand, payer_user_id: UUID) -> RecordContent:
    cents = parse_amount(command.amount)
    if command.entry_type is EntryType.EXPENSE:
        if command.split is None:
            raise invalid("split")
        split = calculate_split(
            cents, command.split.mode, command.split.members, payer_user_id
        )
    else:
        if command.split is not None:
            raise invalid("split")
        split = None
    return RecordContent(
        command.entry_type,
        cents,
        command.category_code,
        command.occurred_at,
        command.note,
        split,
    )


def _split_payload(db: Session, row: RecordRow) -> Payload | None:
    if row.entry_type != "EXPENSE":
        return None
    allocations = db.scalars(
        select(SplitAllocation)
        .where(
            SplitAllocation.record_id == row.id,
            SplitAllocation.content_version == row.content_version,
        )
        .order_by(SplitAllocation.user_id)
    ).all()
    return {
        "record_id": str(row.id),
        "version": row.version,
        "content_version": row.content_version,
        "frozen": row.status == "APPROVED",
        "mode": row.split_mode,
        "members": [
            {
                "user_id": str(item.user_id),
                "weight": {
                    "numerator": str(item.weight_numerator),
                    "denominator": str(item.weight_denominator),
                },
                "amount": format_amount(item.amount_cents),
                "rounding_increment_cents": item.rounding_increment_cents,
            }
            for item in allocations
        ],
        "total": format_amount(sum(item.amount_cents for item in allocations)),
    }


def _summary(row: RecordRow) -> Payload:
    return {
        "id": str(row.id),
        "ledger_id": str(row.ledger_id),
        "root_record_id": str(row.root_record_id or row.id),
        "kind": row.kind,
        "entry_type": row.entry_type,
        "submitted_by_user_id": str(row.submitted_by_user_id),
        "payer_user_id": (
            str(row.payer_user_id) if row.payer_user_id is not None else None
        ),
        "category_code": row.category_code,
        "occurred_at": timestamp(row.occurred_at),
        "note": row.note,
        "correction_reason": row.correction_reason,
        "amount": format_amount(row.amount_cents),
        "status": row.status,
        "version": row.version,
        "content_version": row.content_version,
        "confirmation_status": row.confirmation_status,
        "created_at": timestamp(row.created_at),
        "updated_at": timestamp(row.updated_at),
    }


def _detail(db: Session, row: RecordRow) -> Payload:
    correction = row.kind == "CORRECTION"
    return {
        **_summary(row),
        "content": (
            {
                "entry_type": row.entry_type,
                "target_amount": format_amount(row.target_amount_cents),
                "base_effective_amount": format_amount(row.base_effective_amount_cents),
                "delta_amount": format_amount(row.amount_cents),
                "correction_reason": row.correction_reason,
                "category_code": row.category_code,
                "occurred_at": timestamp(row.occurred_at),
                "note": row.note,
            }
            if correction
            else {
                "entry_type": row.entry_type,
                "amount": format_amount(row.amount_cents),
                "category_code": row.category_code,
                "occurred_at": timestamp(row.occurred_at),
                "note": row.note,
            }
        ),
        "split": (
            _correction_split_payload(db, row)
            if correction
            else _split_payload(db, row)
        ),
        "basis_root_version": row.basis_root_version,
        "basis_adjustment_version": row.basis_adjustment_version,
        "confirmed_content_version": row.confirmed_content_version,
        "confirmed_at": timestamp(row.confirmed_at),
        "confirmed_by_user_id": (
            str(row.confirmed_by_user_id)
            if row.confirmed_by_user_id is not None
            else None
        ),
        "reviewed_at": timestamp(row.reviewed_at),
        "reviewed_by_user_id": (
            str(row.reviewed_by_user_id)
            if row.reviewed_by_user_id is not None
            else None
        ),
        "review_reason": row.review_reason,
        "withdrawn_at": timestamp(row.withdrawn_at),
        "voided_at": timestamp(row.voided_at),
        "void_reason": row.void_reason,
        "source_adjustment_version": row.adjustment_version,
    }


def _persist(
    db: Session,
    row: RecordRow,
    change: RecordChange,
    *,
    actor: User,
    now: datetime,
) -> None:
    updated = change.record
    row.status = updated.status.value
    row.version = updated.version
    row.content_version = updated.content_version
    row.confirmation_status = updated.confirmation_status.value
    row.confirmed_content_version = updated.confirmed_content_version
    row.updated_at = now
    if change.snapshot is not None:
        content = change.snapshot
        row.entry_type = content.entry_type.value
        row.amount_cents = content.amount_cents
        row.category_code = content.category_code
        row.occurred_at = content.occurred_at
        row.note = content.note
        row.split_mode = content.split.mode.value if content.split is not None else None
        db.add(
            RecordContentVersion(
                record_id=row.id,
                content_version=updated.content_version,
                actor_user_id=actor.id,
                change_kind=(
                    change.event.type.value
                    if change.event is not None
                    else RecordEventType.CONTENT_EDITED.value
                ),
                content=_content_payload(content),
                created_at=now,
            )
        )
        if content.split is not None:
            for item in content.split.allocations:
                db.add(
                    SplitAllocation(
                        record_id=row.id,
                        content_version=updated.content_version,
                        user_id=item.user_id,
                        weight_numerator=item.weight.numerator,
                        weight_denominator=item.weight.denominator,
                        amount_cents=item.amount_cents,
                        rounding_increment_cents=item.rounding_increment_cents,
                    )
                )
    if change.event is not None:
        _insert_event(db, row, change.event, actor=actor, now=now)
    db.flush()


def _insert_event(
    db: Session,
    row: RecordRow,
    event,
    *,
    actor: User,
    now: datetime,
) -> None:
    db.add(
        RecordEventRow(
            id=uuid4(),
            record_id=row.id,
            kind=event.type.value,
            actor_user_id=event.actor_user_id,
            status_before=(
                event.status_before.value if event.status_before is not None else None
            ),
            status_after=event.status_after.value,
            version=event.version,
            content_version=event.content_version,
            reason=event.reason,
            is_self_review=event.is_self_review,
            created_at=now,
            request_id=db.info.get("request_id"),
        )
    )
    if event.type is RecordEventType.CONTENT_CONFIRMED:
        row.confirmed_at = now
        row.confirmed_by_user_id = actor.id
    elif event.type in (RecordEventType.APPROVED, RecordEventType.REJECTED):
        row.reviewed_at = now
        row.reviewed_by_user_id = actor.id
        row.review_reason = event.reason
    elif event.type is RecordEventType.WITHDRAWN:
        row.withdrawn_at = now
    elif event.type is RecordEventType.VOIDED:
        row.voided_at = now
        row.voided_by_user_id = actor.id
        row.void_reason = event.reason


def _create_row(
    db: Session,
    change: RecordChange,
    user: User,
    ledger_id: UUID,
    now: datetime,
) -> RecordRow:
    record = change.record
    content = record.content
    row = RecordRow(
        id=record.id,
        ledger_id=ledger_id,
        root_record_id=record.id,
        kind="ORDINARY",
        entry_type=content.entry_type.value,
        submitted_by_user_id=user.id,
        payer_user_id=(user.id if content.entry_type is EntryType.EXPENSE else None),
        category_code=content.category_code,
        occurred_at=content.occurred_at,
        note=content.note,
        correction_reason=None,
        amount_cents=content.amount_cents,
        split_mode=content.split.mode.value if content.split is not None else None,
        status=record.status.value,
        version=record.version,
        content_version=record.content_version,
        confirmation_status=record.confirmation_status.value,
        confirmed_content_version=None,
        adjustment_version=1,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    _persist(db, row, change, actor=user, now=now)
    return row


def _allocations(db: Session, record_id: UUID, content_version: int):
    return db.scalars(
        select(SplitAllocation)
        .where(
            SplitAllocation.record_id == record_id,
            SplitAllocation.content_version == content_version,
        )
        .order_by(SplitAllocation.user_id)
    ).all()


def _load_correction(db: Session, row: RecordRow) -> Correction:
    allocations = _allocations(db, row.id, row.content_version)
    content = CorrectionContent(
        entry_type=EntryType(row.entry_type),
        target_amount_cents=row.target_amount_cents,
        base_effective_amount_cents=row.base_effective_amount_cents,
        delta_cents=row.amount_cents,
        reason=row.correction_reason,
        category_code=row.category_code,
        occurred_at=row.occurred_at,
        note=row.note,
        allocations=tuple(
            Allocation(
                item.user_id,
                Fraction(item.weight_numerator, item.weight_denominator),
                item.amount_cents,
                item.rounding_increment_cents,
            )
            for item in allocations
        ),
    )
    return Correction(
        row.id,
        row.ledger_id,
        row.root_record_id,
        row.submitted_by_user_id,
        content,
        RecordStatus(row.status),
        row.version,
        row.content_version,
        ConfirmationStatus(row.confirmation_status),
        row.confirmed_content_version,
    )


def _correction_payload(content: CorrectionContent, mode: str | None) -> Payload:
    return {
        "entry_type": content.entry_type.value,
        "target_amount_cents": content.target_amount_cents,
        "base_effective_amount_cents": content.base_effective_amount_cents,
        "delta_cents": content.delta_cents,
        "correction_reason": content.reason,
        "category_code": content.category_code,
        "occurred_at": content.occurred_at.isoformat(),
        "note": content.note,
        "split": (
            {
                "mode": mode,
                "members": [
                    {
                        "user_id": str(item.user_id),
                        "weight": {
                            "numerator": str(item.weight.numerator),
                            "denominator": str(item.weight.denominator),
                        },
                        "amount_cents": item.amount_cents,
                        "rounding_increment_cents": item.rounding_increment_cents,
                    }
                    for item in content.allocations
                ],
            }
            if content.entry_type is EntryType.EXPENSE
            else None
        ),
    }


def _persist_correction(
    db: Session,
    row: RecordRow,
    change: CorrectionChange,
    *,
    actor: User,
    now: datetime,
) -> None:
    updated = change.record
    row.status = updated.status.value
    row.version = updated.version
    row.content_version = updated.content_version
    row.confirmation_status = updated.confirmation_status.value
    row.confirmed_content_version = updated.confirmed_content_version
    row.updated_at = now
    if change.snapshot is not None:
        content = change.snapshot
        row.entry_type = content.entry_type.value
        row.target_amount_cents = content.target_amount_cents
        row.base_effective_amount_cents = content.base_effective_amount_cents
        row.amount_cents = content.delta_cents
        row.correction_reason = content.reason
        row.category_code = content.category_code
        row.occurred_at = content.occurred_at
        row.note = content.note
        db.add(
            RecordContentVersion(
                record_id=row.id,
                content_version=updated.content_version,
                actor_user_id=actor.id,
                change_kind=(
                    change.event.type.value
                    if change.event is not None
                    else RecordEventType.CONTENT_EDITED.value
                ),
                content=_correction_payload(content, row.split_mode),
                created_at=now,
            )
        )
        for item in content.allocations:
            db.add(
                SplitAllocation(
                    record_id=row.id,
                    content_version=updated.content_version,
                    user_id=item.user_id,
                    weight_numerator=item.weight.numerator,
                    weight_denominator=item.weight.denominator,
                    amount_cents=item.amount_cents,
                    rounding_increment_cents=item.rounding_increment_cents,
                )
            )
    if change.event is not None:
        _insert_event(db, row, change.event, actor=actor, now=now)
    db.flush()


def _create_correction_row(
    db: Session,
    change: CorrectionChange,
    user: User,
    root: RecordRow,
    command: CorrectionCommand,
    now: datetime,
) -> RecordRow:
    content = change.record.content
    row = RecordRow(
        id=change.record.id,
        ledger_id=root.ledger_id,
        root_record_id=root.id,
        kind="CORRECTION",
        entry_type=content.entry_type.value,
        submitted_by_user_id=user.id,
        payer_user_id=root.payer_user_id,
        category_code=content.category_code,
        occurred_at=content.occurred_at,
        note=content.note,
        correction_reason=content.reason,
        amount_cents=content.delta_cents,
        target_amount_cents=content.target_amount_cents,
        base_effective_amount_cents=content.base_effective_amount_cents,
        basis_root_version=command.expected_root_version,
        basis_adjustment_version=command.expected_adjustment_version,
        split_mode=root.split_mode,
        status=change.record.status.value,
        version=change.record.version,
        content_version=change.record.content_version,
        confirmation_status=change.record.confirmation_status.value,
        confirmed_content_version=None,
        adjustment_version=1,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    _persist_correction(db, row, change, actor=user, now=now)
    return row


def _approved_correction(
    db: Session, root: RecordRow, *, exclude: UUID | None = None
) -> RecordRow | None:
    statement = select(RecordRow).where(
        RecordRow.root_record_id == root.id,
        RecordRow.kind == "CORRECTION",
        RecordRow.status == "APPROVED",
    )
    if exclude is not None:
        statement = statement.where(RecordRow.id != exclude)
    return db.scalar(
        statement.order_by(RecordRow.reviewed_at.desc(), RecordRow.id.desc()).limit(1)
    )


def _effective_amount(db: Session, root: RecordRow) -> int:
    approved = db.scalars(
        select(RecordRow).where(
            RecordRow.root_record_id == root.id,
            RecordRow.kind == "CORRECTION",
            RecordRow.status == "APPROVED",
        )
    ).all()
    return root.amount_cents + sum(item.amount_cents for item in approved)


def _allocation_map(db: Session, row: RecordRow) -> dict[UUID, int]:
    return {
        item.user_id: item.amount_cents
        for item in _allocations(db, row.id, row.content_version)
    }


def _frozen_weights(db: Session, root: RecordRow) -> dict[UUID, Fraction]:
    return {
        item.user_id: Fraction(item.weight_numerator, item.weight_denominator)
        for item in _allocations(db, root.id, root.content_version)
    }


def _correction_split_payload(db: Session, row: RecordRow) -> Payload | None:
    if row.entry_type != "EXPENSE":
        return None
    allocations = _allocations(db, row.id, row.content_version)
    root = db.get(RecordRow, row.root_record_id)
    assert root is not None
    if row.status == "APPROVED":
        effective: dict[UUID, int] = {
            item.user_id: item.amount_cents for item in allocations
        }
    else:
        source = _approved_correction(db, root, exclude=row.id) or root
        effective = _allocation_map(db, source)
    return {
        "record_id": str(row.id),
        "version": row.version,
        "content_version": row.content_version,
        "frozen": row.status == "APPROVED",
        "mode": row.split_mode,
        "members": [
            {
                "user_id": str(item.user_id),
                "weight": {
                    "numerator": str(item.weight_numerator),
                    "denominator": str(item.weight_denominator),
                },
                "amount": format_amount(item.amount_cents),
                "delta_amount": format_amount(
                    item.amount_cents - effective.get(item.user_id, 0)
                ),
                "rounding_increment_cents": item.rounding_increment_cents,
            }
            for item in allocations
        ],
        "total": format_amount(sum(item.amount_cents for item in allocations)),
    }


def _page(items: list[Payload], page: int, page_size: int, total: int) -> Payload:
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "has_next": (page - 1) * page_size + page_size < total,
    }


def _canonical(content: RecordContent) -> Payload:
    return _content_payload(content)


class RecordService:
    def __init__(self, sessions: sessionmaker) -> None:
        self._sessions = sessions

    def categories(self, info: RequestInfo, token: str | None, ledger_id: UUID) -> list:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            return [
                {"code": code, "entry_type": entry_type, "label": label}
                for entry_type, entries in CATEGORY_CODES.items()
                for code, label in entries
            ]

    def submit(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        key: UUID,
        command: RecordCommand,
    ) -> tuple[Payload, bool]:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            content = _content_from_command(command, user.id)
            creation = Creation(
                "create_record",
                f"{ledger_id}:{user.id}",
                key,
                fingerprint(_canonical(content)),
            )
            prior = creation.find(db)
            if prior is not None:
                return prior["detail"], True
            members = _eligible_members(db, ledger_id)
            change = submit_record(uuid4(), _access(context, user), content, members)
            now = now_utc()
            row = _create_row(db, change, user, ledger_id, now)
            detail = _detail(db, row)
            creation.complete(db, {"detail": detail, "submitted_at": timestamp(now)})
            return detail, False

    def submit_correction(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        root_id: UUID,
        key: UUID,
        command: CorrectionCommand,
    ) -> tuple[Payload, bool]:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            root = _row(db, ledger_id, root_id, lock=True)
            if root.kind != "ORDINARY":
                raise DomainError("RESOURCE_NOT_FOUND")
            if root.status != "APPROVED":
                raise DomainError("RECORD_STATE_CONFLICT")
            if (
                user.id != root.submitted_by_user_id
                and context.membership.role != "ADMIN"
            ):
                raise DomainError("FORBIDDEN")
            creation = Creation(
                "create_record",
                f"{ledger_id}:{user.id}",
                key,
                fingerprint(
                    {
                        "kind": "CORRECTION",
                        "root_record_id": str(root.id),
                        "target_amount": command.target_amount,
                        "correction_reason": command.correction_reason,
                        "expected_root_version": command.expected_root_version,
                        "expected_adjustment_version": (
                            command.expected_adjustment_version
                        ),
                    }
                ),
            )
            prior = creation.find(db)
            if prior is not None:
                return prior["detail"], True
            if self._pending_correction(db, root.id) is not None:
                raise DomainError("PENDING_CORRECTION_EXISTS")
            if (
                command.expected_root_version != root.version
                or command.expected_adjustment_version != root.adjustment_version
            ):
                raise DomainError("CORRECTION_BASIS_CONFLICT")
            target = parse_amount(
                command.target_amount, allow_zero=True, field="target_amount"
            )
            content = compute_correction(
                entry_type=EntryType(root.entry_type),
                target_amount_cents=target,
                base_effective_amount_cents=_effective_amount(db, root),
                reason=command.correction_reason,
                category_code=root.category_code,
                occurred_at=root.occurred_at,
                note=root.note,
                weights=_frozen_weights(db, root),
            )
            if not self._correction_participants_ok(db, root, content, None):
                raise DomainError("CORRECTION_PARTICIPANT_UNAVAILABLE")
            now = now_utc()
            change = submit_correction(
                uuid4(), _access(context, user), root.id, content
            )
            try:
                row = _create_correction_row(db, change, user, root, command, now)
            except IntegrityError as exc:
                raise DomainError("PENDING_CORRECTION_EXISTS") from exc
            detail = _detail(db, row)
            creation.complete(db, {"detail": detail, "submitted_at": timestamp(now)})
            return detail, False

    def preview_correction(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        root_id: UUID,
        command: CorrectionCommand,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            context.require_open()
            root = _row(db, ledger_id, root_id)
            if root.kind != "ORDINARY" or root.status != "APPROVED":
                raise DomainError("RECORD_STATE_CONFLICT")
            if (
                user.id != root.submitted_by_user_id
                and context.membership.role != "ADMIN"
            ):
                raise DomainError("FORBIDDEN")
            if (
                command.expected_root_version != root.version
                or command.expected_adjustment_version != root.adjustment_version
            ):
                raise DomainError("CORRECTION_BASIS_CONFLICT")
            base = _effective_amount(db, root)
            target = parse_amount(
                command.target_amount, allow_zero=True, field="target_amount"
            )
            content = compute_correction(
                entry_type=EntryType(root.entry_type),
                target_amount_cents=target,
                base_effective_amount_cents=base,
                reason=command.correction_reason,
                category_code=root.category_code,
                occurred_at=root.occurred_at,
                note=root.note,
                weights=_frozen_weights(db, root),
            )
            effective = _allocation_map(db, root)
            return {
                "root_record_id": str(root.id),
                "root_version": root.version,
                "adjustment_version": root.adjustment_version,
                "base_effective_amount": format_amount(base),
                "target_amount": format_amount(content.target_amount_cents),
                "delta_amount": format_amount(content.delta_cents),
                "correction_reason": content.reason,
                "mode": root.split_mode,
                "members": [
                    {
                        "user_id": str(item.user_id),
                        "weight": {
                            "numerator": str(item.weight.numerator),
                            "denominator": str(item.weight.denominator),
                        },
                        "amount": format_amount(item.amount_cents),
                        "delta_amount": format_amount(
                            item.amount_cents - effective.get(item.user_id, 0)
                        ),
                    }
                    for item in content.allocations
                ],
                "pending_correction": self._pending_correction(db, root.id) is not None,
                "participants_available": self._correction_participants_ok(
                    db, root, content, None
                ),
            }

    @staticmethod
    def _pending_correction(db: Session, root_id: UUID) -> UUID | None:
        return db.scalar(
            select(RecordRow.id).where(
                RecordRow.root_record_id == root_id,
                RecordRow.kind == "CORRECTION",
                RecordRow.status == "PENDING_REVIEW",
            )
        )

    def _check_correction_basis(
        self, db: Session, row: RecordRow, root: RecordRow
    ) -> None:
        if (
            row.basis_root_version != root.version
            or row.basis_adjustment_version != root.adjustment_version
            or _effective_amount(db, root) != row.base_effective_amount_cents
        ):
            raise DomainError("CORRECTION_BASIS_CONFLICT")

    def _correction_participants_ok(
        self,
        db: Session,
        root: RecordRow,
        content: CorrectionContent,
        correction_id: UUID | None,
    ) -> bool:
        if root.entry_type != "EXPENSE":
            return True
        target = {item.user_id: item.amount_cents for item in content.allocations}
        source = _approved_correction(db, root, exclude=correction_id) or root
        effective = _allocation_map(db, source)
        affected = {
            user_id
            for user_id in target.keys() | effective.keys()
            if target.get(user_id, 0) != effective.get(user_id, 0)
        }
        if affected and root.payer_user_id is not None:
            affected.add(root.payer_user_id)
        return affected <= _eligible_members(db, root.ledger_id)

    def _edit_correction(
        self,
        db: Session,
        user: User,
        context: LedgerContext,
        row: RecordRow,
        command: RecordEdit,
    ) -> Payload:
        changes = command.changes
        if "target_amount" not in changes and "correction_reason" not in changes:
            raise invalid("target_amount")
        expected_root_version = changes.get("expected_root_version")
        expected_adjustment_version = changes.get("expected_adjustment_version")
        if expected_root_version is None or expected_adjustment_version is None:
            raise invalid("expected_root_version")
        root = db.get(RecordRow, row.root_record_id, with_for_update=True)
        if root is None or root.status != "APPROVED":
            raise DomainError("CORRECTION_BASIS_CONFLICT")
        self._check_correction_basis(db, row, root)
        if (expected_root_version, expected_adjustment_version) != (
            root.version,
            root.adjustment_version,
        ):
            raise DomainError("CORRECTION_BASIS_CONFLICT")
        target = (
            parse_amount(
                str(changes["target_amount"]),
                allow_zero=True,
                field="target_amount",
            )
            if "target_amount" in changes
            else row.target_amount_cents
        )
        reason = (
            str(changes["correction_reason"])
            if "correction_reason" in changes
            else row.correction_reason
        )
        content = compute_correction(
            entry_type=EntryType(root.entry_type),
            target_amount_cents=target,
            base_effective_amount_cents=row.base_effective_amount_cents,
            reason=reason,
            category_code=root.category_code,
            occurred_at=root.occurred_at,
            note=root.note,
            weights=_frozen_weights(db, root),
        )
        domain = _load_correction(db, row)
        change = domain.revise(
            _access(context, user), command.expected_version, content
        )
        if not self._correction_participants_ok(db, root, content, row.id):
            raise DomainError("CORRECTION_PARTICIPANT_UNAVAILABLE")
        _persist_correction(db, row, change, actor=user, now=now_utc())
        return _detail(db, row)

    def list(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        query: RecordQuery,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            filters = [RecordRow.ledger_id == ledger_id]
            if query.kind is not None:
                filters.append(RecordRow.kind == query.kind)
            if query.entry_type is not None:
                filters.append(RecordRow.entry_type == query.entry_type)
            if query.status is not None:
                filters.append(RecordRow.status == query.status)
            if query.confirmation_status is not None:
                filters.append(
                    RecordRow.confirmation_status == query.confirmation_status
                )
            if query.category_code is not None:
                filters.append(RecordRow.category_code == query.category_code)
            if query.root_record_id is not None:
                filters.append(RecordRow.root_record_id == query.root_record_id)
            if query.member_user_id is not None:
                member = query.member_user_id
                participants = select(SplitAllocation.record_id).where(
                    SplitAllocation.record_id == RecordRow.id,
                    SplitAllocation.content_version == RecordRow.content_version,
                    SplitAllocation.user_id == member,
                )
                relations = {
                    "SUBMITTER": RecordRow.submitted_by_user_id == member,
                    "PAYER": RecordRow.payer_user_id == member,
                    "PARTICIPANT": participants.exists(),
                }
                if query.member_relation == "ANY":
                    filters.append(or_(*relations.values()))
                elif query.member_relation in relations:
                    filters.append(relations[query.member_relation])
                else:
                    raise invalid("member_relation")
            elif query.member_relation != "ANY":
                raise invalid("member_relation")
            if query.occurred_from is not None:
                filters.append(RecordRow.occurred_at >= query.occurred_from)
            if query.occurred_before is not None:
                filters.append(RecordRow.occurred_at < query.occurred_before)
            if query.amount_min is not None:
                filters.append(
                    RecordRow.amount_cents
                    >= parse_amount(
                        query.amount_min, allow_zero=True, field="amount_min"
                    )
                )
            if query.amount_max is not None:
                filters.append(
                    RecordRow.amount_cents
                    <= parse_amount(
                        query.amount_max, allow_zero=True, field="amount_max"
                    )
                )
            if query.q is not None:
                filters.append(
                    or_(
                        RecordRow.note.icontains(query.q, autoescape=True),
                        RecordRow.correction_reason.icontains(query.q, autoescape=True),
                    )
                )
            total = db.scalar(
                select(func.count()).select_from(RecordRow).where(*filters)
            )
            rows = db.scalars(
                select(RecordRow)
                .where(*filters)
                .order_by(*query.order_by())
                .offset((query.page - 1) * query.page_size)
                .limit(query.page_size)
            ).all()
            return _page(
                [_summary(row) for row in rows], query.page, query.page_size, total
            )

    def get(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, record_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            return _detail(db, _row(db, ledger_id, record_id))

    def edit(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        record_id: UUID,
        command: RecordEdit,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            row = _row(db, ledger_id, record_id, lock=True)
            if row.kind == "CORRECTION":
                return self._edit_correction(db, user, context, row, command)
            if {
                "target_amount",
                "correction_reason",
                "expected_root_version",
                "expected_adjustment_version",
            } & set(command.changes):
                raise invalid("target_amount")
            domain = _load_domain(db, row)
            changes = command.changes
            entry_type = domain.content.entry_type
            if "entry_type" in changes and changes["entry_type"] != entry_type.value:
                raise DomainError("SPLIT_REVISION_REQUIRED")
            amount_cents = domain.content.amount_cents
            if "amount" in changes:
                amount_cents = parse_amount(str(changes["amount"]))
            split = domain.content.split
            if amount_cents != domain.content.amount_cents and split is not None:
                if split.mode is SplitMode.AMOUNT:
                    raise DomainError("SPLIT_REVISION_REQUIRED")
                weights = {item.user_id: item.weight for item in split.allocations}
                split = Split(split.mode, allocate_by_weight(amount_cents, weights))
            content = RecordContent(
                entry_type,
                amount_cents,
                str(changes.get("category_code", domain.content.category_code)),
                changes.get("occurred_at", domain.content.occurred_at),
                changes["note"] if "note" in changes else domain.content.note,
                split,
            )
            members = _eligible_members(db, ledger_id)
            change = domain.revise_content(
                _access(context, user), command.expected_version, content, members
            )
            _persist(db, row, change, actor=user, now=now_utc())
            return _detail(db, row)

    def confirm(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        record_id: UUID,
        expected_version: int,
        expected_content_version: int,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            row = _row(db, ledger_id, record_id, lock=True)
            now = now_utc()
            if row.kind == "CORRECTION":
                domain = _load_correction(db, row)
                change = domain.confirm_content(
                    _access(context, user), expected_version, expected_content_version
                )
                _persist_correction(db, row, change, actor=user, now=now)
                return _detail(db, row)
            domain = _load_domain(db, row)
            change = domain.confirm_content(
                _access(context, user), expected_version, expected_content_version
            )
            _persist(db, row, change, actor=user, now=now)
            return _detail(db, row)

    def review(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        record_id: UUID,
        expected_version: int,
        expected_content_version: int,
        decision: ReviewDecision,
        reason: str | None,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            row = _row(db, ledger_id, record_id, lock=True)
            now = now_utc()
            access = _access(context, user)
            if row.kind == "CORRECTION":
                domain = _load_correction(db, row)
                change = domain.review(
                    access,
                    expected_version,
                    expected_content_version,
                    decision,
                    reason=reason,
                )
                root = None
                if decision is ReviewDecision.APPROVE:
                    root = db.get(RecordRow, row.root_record_id, with_for_update=True)
                    if root is None or root.status != "APPROVED":
                        raise DomainError("CORRECTION_BASIS_CONFLICT")
                    self._check_correction_basis(db, row, root)
                    active = db.scalar(
                        select(func.count())
                        .select_from(SettlementRow)
                        .where(
                            SettlementRow.root_record_id == root.id,
                            SettlementRow.status.in_(
                                ("PENDING_PAYMENT", "PENDING_RECEIPT")
                            ),
                        )
                    )
                    if active:
                        raise DomainError("SOURCE_SETTLEMENT_ACTIVE")
                    if not self._correction_participants_ok(
                        db, root, change.record.content, row.id
                    ):
                        raise DomainError("CORRECTION_PARTICIPANT_UNAVAILABLE")
                _persist_correction(db, row, change, actor=user, now=now)
                if root is not None:
                    root.adjustment_version += 1
                    budgets.evaluate_ledger_budgets(db, ledger_id)
                return _detail(db, row)
            domain = _load_domain(db, row)
            members = _eligible_members(db, ledger_id)
            change = domain.review(
                access,
                expected_version,
                expected_content_version,
                decision,
                members,
                reason=reason,
            )
            _persist(db, row, change, actor=user, now=now)
            if decision is ReviewDecision.APPROVE:
                budgets.evaluate_ledger_budgets(db, ledger_id)
            return _detail(db, row)

    def withdraw(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        record_id: UUID,
        expected_version: int,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            row = _row(db, ledger_id, record_id, lock=True)
            now = now_utc()
            if row.kind == "CORRECTION":
                domain = _load_correction(db, row)
                change = domain.withdraw(_access(context, user), expected_version)
                _persist_correction(db, row, change, actor=user, now=now)
                return _detail(db, row)
            domain = _load_domain(db, row)
            change = domain.withdraw(_access(context, user), expected_version)
            _persist(db, row, change, actor=user, now=now)
            return _detail(db, row)

    def resubmit(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        record_id: UUID,
        expected_version: int,
        command: RecordCommand | CorrectionResubmission,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            row = _row(db, ledger_id, record_id, lock=True)
            now = now_utc()
            access = _access(context, user)
            if row.kind == "CORRECTION":
                if not isinstance(command, CorrectionResubmission):
                    raise invalid("target_amount")
                root = db.get(RecordRow, row.root_record_id, with_for_update=True)
                if root is None or root.status != "APPROVED":
                    raise DomainError("CORRECTION_BASIS_CONFLICT")
                pending = self._pending_correction(db, root.id)
                if pending is not None:
                    raise DomainError("PENDING_CORRECTION_EXISTS")
                if (
                    command.expected_root_version != root.version
                    or command.expected_adjustment_version != root.adjustment_version
                ):
                    raise DomainError("CORRECTION_BASIS_CONFLICT")
                base = _effective_amount(db, root)
                content = compute_correction(
                    entry_type=EntryType(root.entry_type),
                    target_amount_cents=parse_amount(
                        command.target_amount,
                        allow_zero=True,
                        field="target_amount",
                    ),
                    base_effective_amount_cents=base,
                    reason=command.correction_reason,
                    category_code=root.category_code,
                    occurred_at=root.occurred_at,
                    note=root.note,
                    weights=_frozen_weights(db, root),
                )
                domain = _load_correction(db, row)
                change = domain.resubmit(access, expected_version, content)
                if not self._correction_participants_ok(db, root, content, row.id):
                    raise DomainError("CORRECTION_PARTICIPANT_UNAVAILABLE")
                _persist_correction(db, row, change, actor=user, now=now)
                row.basis_root_version = root.version
                row.basis_adjustment_version = root.adjustment_version
                return _detail(db, row)
            if not isinstance(command, RecordCommand):
                raise invalid("amount")
            domain = _load_domain(db, row)
            content = _content_from_command(command, row.submitted_by_user_id)
            members = _eligible_members(db, ledger_id)
            change = domain.resubmit(access, expected_version, content, members)
            _persist(db, row, change, actor=user, now=now)
            return _detail(db, row)

    def void(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        record_id: UUID,
        expected_version: int,
        reason: str | None,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            row = _row(db, ledger_id, record_id, lock=True)
            if row.kind != "ORDINARY":
                raise DomainError("RECORD_STATE_CONFLICT")
            active = db.scalar(
                select(func.count())
                .select_from(RecordRow)
                .where(
                    RecordRow.root_record_id == row.id,
                    RecordRow.kind == "CORRECTION",
                    RecordRow.status.in_(("PENDING_REVIEW", "APPROVED")),
                )
            )
            if active:
                raise DomainError("RECORD_VOID_BLOCKED")
            settled = db.scalar(
                select(func.count())
                .select_from(SettlementRow)
                .where(
                    SettlementRow.root_record_id == row.id,
                    SettlementRow.status != "CANCELLED",
                )
            )
            if settled:
                raise DomainError("RECORD_VOID_BLOCKED")
            domain = _load_domain(db, row)
            change = domain.void(
                _access(context, user), expected_version, reason=reason
            )
            now = now_utc()
            _persist(db, row, change, actor=user, now=now)
            row.adjustment_version += 1
            budgets.evaluate_ledger_budgets(db, ledger_id)
            return _detail(db, row)

    def change_review(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, record_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            row = _row(db, ledger_id, record_id)
            if row.kind == "CORRECTION":
                current = _correction_payload(
                    _load_correction(db, row).content, row.split_mode
                )
            else:
                current = _content_payload(_load_domain(db, row).content)
            previous = (
                db.get(RecordContentVersion, (row.id, row.content_version - 1))
                if row.content_version > 1
                else None
            )
            baseline = previous.content if previous is not None else None
            differences = (
                {
                    key: {"before": baseline[key], "after": value}
                    for key, value in current.items()
                    if key in baseline and baseline[key] != value
                }
                if baseline is not None
                else {}
            )
            return {
                "record_id": str(row.id),
                "version": row.version,
                "content_version": row.content_version,
                "confirmation_status": row.confirmation_status,
                "can_confirm": (
                    row.status == "PENDING_REVIEW"
                    and row.confirmation_status == "REQUIRED"
                ),
                "baseline_content_version": row.content_version - 1
                if previous is not None
                else None,
                "baseline": baseline,
                "current": current,
                "differences": differences,
            }

    def get_split(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, record_id: UUID
    ) -> Payload | None:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            row = _row(db, ledger_id, record_id)
            if row.kind == "CORRECTION":
                return _correction_split_payload(db, row)
            return _split_payload(db, row)

    def preview_split(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        amount: str,
        spec: SplitSpec,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            cents = parse_amount(amount)
            payer = user.id
            split = calculate_split(cents, spec.mode, spec.members, payer)
            return {
                "payer_user_id": str(payer),
                "amount": format_amount(cents),
                "mode": split.mode.value,
                "members": [
                    {
                        "user_id": str(item.user_id),
                        "weight": {
                            "numerator": str(item.weight.numerator),
                            "denominator": str(item.weight.denominator),
                        },
                        "amount": format_amount(item.amount_cents),
                        "rounding_increment_cents": item.rounding_increment_cents,
                    }
                    for item in split.allocations
                ],
                "total": format_amount(
                    sum(item.amount_cents for item in split.allocations)
                ),
            }

    def events(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, record_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            _row(db, ledger_id, record_id)
            rows = db.scalars(
                select(RecordEventRow)
                .where(RecordEventRow.record_id == record_id)
                .order_by(RecordEventRow.created_at.desc(), RecordEventRow.id.desc())
            ).all()
            return {
                "items": [
                    {
                        "id": str(event.id),
                        "record_id": str(event.record_id),
                        "event_type": event.kind,
                        "actor_user_id": str(event.actor_user_id),
                        "status_before": event.status_before,
                        "status_after": event.status_after,
                        "version": event.version,
                        "content_version": event.content_version,
                        "reason": event.reason,
                        "is_self_review": event.is_self_review,
                        "created_at": timestamp(event.created_at),
                    }
                    for event in rows
                ],
                "page": 1,
                "page_size": len(rows),
                "total": len(rows),
                "has_next": False,
            }

    def source(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, record_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            row = _row(db, ledger_id, record_id)
            if row.kind != "ORDINARY":
                raise DomainError("RESOURCE_NOT_FOUND")
            approved = db.scalars(
                select(RecordRow).where(
                    RecordRow.root_record_id == row.id,
                    RecordRow.kind == "CORRECTION",
                    RecordRow.status == "APPROVED",
                )
            ).all()
            pending = db.scalars(
                select(RecordRow.id).where(
                    RecordRow.root_record_id == row.id,
                    RecordRow.kind == "CORRECTION",
                    RecordRow.status == "PENDING_REVIEW",
                )
            ).all()
            effective = 0
            if row.status == "APPROVED":
                effective = row.amount_cents + sum(
                    item.amount_cents for item in approved
                )
            split = _split_payload(db, row)
            settlements = db.scalars(
                select(SettlementRow).where(SettlementRow.root_record_id == row.id)
            ).all()
            completed = [item for item in settlements if item.status == "COMPLETED"]
            active = [
                item
                for item in settlements
                if item.status in ("PENDING_PAYMENT", "PENDING_RECEIPT")
            ]
            return {
                "root_record_id": str(row.id),
                "root_version": row.version,
                "root_status": row.status,
                "adjustment_version": row.adjustment_version,
                "settlement_version": row.settlement_version,
                "original_amount": format_amount(row.amount_cents),
                "effective_amount": format_amount(effective),
                "approved_correction_ids": [str(item.id) for item in approved],
                "pending_correction_ids": [str(item) for item in pending],
                "payer_user_id": (
                    str(row.payer_user_id) if row.payer_user_id is not None else None
                ),
                "participants": (
                    [member["user_id"] for member in split["members"]]
                    if split is not None
                    else []
                ),
                "active_settlement_count": len(active),
                "completed_net_payments": [
                    {
                        "payer_user_id": str(item.payer_user_id),
                        "payee_user_id": str(item.payee_user_id),
                        "amount": format_amount(item.amount_cents),
                    }
                    for item in completed
                ],
            }

    def submission_receipt(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        key: UUID,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            receipt = db.get(
                CreationReceipt, ("create_record", f"{ledger_id}:{user.id}", key)
            )
            if receipt is None:
                raise DomainError("SUBMISSION_RESULT_NOT_FOUND")
            detail = receipt.result["detail"]
            return {
                "submission_key": str(key),
                "record_id": detail["id"],
                "record_uri": f"/api/v1/ledgers/{ledger_id}/records/{detail['id']}",
                "committed_at": receipt.result["submitted_at"],
            }
