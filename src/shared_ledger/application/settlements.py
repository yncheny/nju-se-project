"""Settlement generation, payment declarations and attached requests."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from shared_ledger.domain.errors import DomainError, invalid
from shared_ledger.domain.money import format_amount
from shared_ledger.domain.settlements import (
    ACTIVE_STATUSES,
    Balance,
    RequestKind,
    RequestStatus,
    Settlement,
    SettlementStatus,
    compute_balances,
    plan_settlements,
)
from shared_ledger.storage.models import (
    Ledger,
    Membership,
    SettlementEvent,
    SettlementGeneration,
    SettlementRequest,
    User,
)
from shared_ledger.storage.models import (
    Record as RecordRow,
)
from shared_ledger.storage.models import (
    Settlement as SettlementRow,
)

from .access import authorize_ledger_write as _authorized_write
from .access import load_context
from .common import Creation, Payload, RequestInfo, fingerprint, now_utc, timestamp
from .event_writes import append_ledger_event
from .identity import authorized
from .records import (
    _allocation_map,
    _approved_correction,
    _effective_amount,
    _row,
)


@dataclass(frozen=True, slots=True)
class SourceBasis:
    expected_root_version: int
    expected_adjustment_version: int
    expected_settlement_version: int


@dataclass(frozen=True, slots=True)
class SettlementQuery:
    page: int = 1
    page_size: int = 20
    status: str | None = None
    root_record_id: UUID | None = None
    sort: str = "-created_at,-id"


@dataclass(frozen=True, slots=True)
class RequestQuery:
    page: int = 1
    page_size: int = 20
    status: str | None = None
    kind: str | None = None
    settlement_id: UUID | None = None
    sort: str = "-created_at,-id"


@dataclass(frozen=True, slots=True)
class Decision:
    expected_request_version: int
    expected_settlement_version: int
    approve: bool
    reason: str | None


def _settlement_row(
    db: Session, ledger_id: UUID, settlement_id: UUID, *, lock: bool = False
) -> SettlementRow:
    statement = select(SettlementRow).where(
        SettlementRow.id == settlement_id, SettlementRow.ledger_id == ledger_id
    )
    if lock:
        statement = statement.with_for_update()
    row = db.scalar(statement)
    if row is None:
        raise DomainError("RESOURCE_NOT_FOUND")
    return row


def _source_root(
    db: Session, ledger_id: UUID, root_id: UUID, *, lock: bool = False
) -> RecordRow:
    root = _row(db, ledger_id, root_id, lock=lock)
    if (
        root.kind != "ORDINARY"
        or root.entry_type != "EXPENSE"
        or root.status != "APPROVED"
    ):
        raise DomainError("RECORD_STATE_CONFLICT")
    return root


def _completed_payments(db: Session, root_id: UUID) -> list[tuple[UUID, UUID, int]]:
    rows = db.execute(
        select(
            SettlementRow.payer_user_id,
            SettlementRow.payee_user_id,
            SettlementRow.amount_cents,
        ).where(
            SettlementRow.root_record_id == root_id,
            SettlementRow.status == SettlementStatus.COMPLETED.value,
        )
    ).all()
    return [(row[0], row[1], row[2]) for row in rows]


def _active_count(db: Session, root_id: UUID) -> int:
    return db.scalar(
        select(func.count())
        .select_from(SettlementRow)
        .where(
            SettlementRow.root_record_id == root_id,
            SettlementRow.status.in_([status.value for status in ACTIVE_STATUSES]),
        )
    )


def _balances(db: Session, root: RecordRow) -> dict[UUID, Balance]:
    source = _approved_correction(db, root) or root
    targets = _allocation_map(db, source)
    return compute_balances(
        root.payer_user_id, targets, _completed_payments(db, root.id)
    )


def _settlement_summary(row: SettlementRow) -> Payload:
    return {
        "id": str(row.id),
        "ledger_id": str(row.ledger_id),
        "root_record_id": str(row.root_record_id),
        "generation_id": str(row.generation_id),
        "payer_user_id": str(row.payer_user_id),
        "payee_user_id": str(row.payee_user_id),
        "amount": format_amount(row.amount_cents),
        "status": row.status,
        "version": row.version,
        "payment_mark_round": row.payment_mark_round,
        "created_at": timestamp(row.created_at),
        "updated_at": timestamp(row.updated_at),
        "paid_at": timestamp(row.paid_at),
        "confirmed_at": timestamp(row.confirmed_at),
        "cancelled_at": timestamp(row.cancelled_at),
    }


def _request_payload(row: SettlementRequest) -> Payload:
    return {
        "id": str(row.id),
        "settlement_id": str(row.settlement_id),
        "kind": row.kind,
        "status": row.status,
        "initiator_user_id": str(row.initiator_user_id),
        "decider_user_id": str(row.decider_user_id),
        "target_payment_round": row.target_payment_round,
        "settlement_version": row.settlement_version,
        "version": row.version,
        "reason": row.reason,
        "created_at": timestamp(row.created_at),
        "decided_at": timestamp(row.decided_at),
        "decision_reason": row.decision_reason,
        "closed_reason": row.closed_reason,
    }


def _generation_payload(db: Session, generation: SettlementGeneration) -> Payload:
    rows = db.scalars(
        select(SettlementRow)
        .where(SettlementRow.generation_id == generation.id)
        .order_by(SettlementRow.created_at, SettlementRow.id)
    ).all()
    return {
        "id": str(generation.id),
        "ledger_id": str(generation.ledger_id),
        "root_record_id": str(generation.root_record_id),
        "generation_number": generation.generation_number,
        "root_version": generation.root_version,
        "adjustment_version": generation.adjustment_version,
        "settlement_version": generation.settlement_version,
        "created_at": timestamp(generation.created_at),
        "settlements": [_settlement_summary(row) for row in rows],
    }


def _page(items: list[Payload], page: int, page_size: int, total: int) -> Payload:
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "has_next": (page - 1) * page_size + page_size < total,
    }


def _event(
    db: Session,
    settlement: SettlementRow,
    kind: str,
    actor_user_id: UUID,
    *,
    before: str | None,
    reason: str | None,
    now: datetime,
) -> None:
    db.add(
        SettlementEvent(
            id=uuid4(),
            settlement_id=settlement.id,
            kind=kind,
            actor_user_id=actor_user_id,
            status_before=before,
            status_after=settlement.status,
            version=settlement.version,
            reason=reason,
            created_at=now,
            request_id=db.info.get("request_id"),
            payment_mark_round=settlement.payment_mark_round,
        )
    )


def _request_event(
    db: Session,
    request: SettlementRequest,
    settlement: SettlementRow,
    actor_id: UUID,
    now: datetime,
    *,
    created: bool = False,
) -> None:
    code = "CREATED" if created else request.status
    append_ledger_event(
        db,
        db.get_one(Ledger, settlement.ledger_id),
        actor_id,
        f"SETTLEMENT_REQUEST_{code}",
        now,
        {
            "settlement_request_id": str(request.id),
            "settlement_id": str(settlement.id),
            "settlement_request_version": request.version,
            "request_kind": request.kind,
            "target_payment_round": request.target_payment_round,
            "before": None if created else "PENDING",
            "after": request.status,
            "result_code": request.closed_reason or "OK",
            "reason": request.reason
            if created
            else request.closed_reason or request.decision_reason,
        },
    )


def _close_for_lost_authority(
    db: Session,
    request: SettlementRequest,
    row: SettlementRow,
    actor_id: UUID,
    now: datetime,
) -> None:
    request.status = RequestStatus.CLOSED.value
    request.closed_reason = "AUTHORITY_CHANGED"
    request.decided_at = now
    request.version += 1
    row.version += 1
    row.updated_at = now
    _event(
        db,
        row,
        "CANCEL_SETTLEMENT_CLOSED",
        actor_id,
        before=row.status,
        reason=request.closed_reason,
        now=now,
    )
    _request_event(db, request, row, actor_id, now)


def end_requests_for_lost_admin(
    db: Session, ledger_id: UUID, user_id: UUID, actor_id: UUID, now: datetime
) -> None:
    """Caller holds the ledger write guard; main settlement facts are unchanged."""
    rows = db.execute(
        select(SettlementRequest, SettlementRow)
        .join(SettlementRow, SettlementRow.id == SettlementRequest.settlement_id)
        .where(
            SettlementRow.ledger_id == ledger_id,
            SettlementRequest.initiator_user_id == user_id,
            SettlementRequest.kind == RequestKind.CANCEL_SETTLEMENT.value,
            SettlementRequest.status == RequestStatus.PENDING.value,
        )
    ).all()
    for request, row in rows:
        _close_for_lost_authority(db, request, row, actor_id, now)


def _close_pending(
    db: Session,
    settlement: SettlementRow,
    actor_id: UUID,
    kind: RequestKind,
    reason: str,
    now: datetime,
) -> None:
    rows = db.scalars(
        select(SettlementRequest).where(
            SettlementRequest.settlement_id == settlement.id,
            SettlementRequest.kind == kind.value,
            SettlementRequest.status == RequestStatus.PENDING.value,
        )
    ).all()
    for row in rows:
        row.status = RequestStatus.CLOSED.value
        row.closed_reason = reason
        row.decided_at = now
        row.version += 1
        _request_event(db, row, settlement, actor_id, now)


class SettlementService:
    def __init__(self, sessions: sessionmaker) -> None:
        self._sessions = sessions

    # -- source balances and generation --------------------------------

    def balances(
        self, info: RequestInfo, token: str | None, ledger_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            roots = db.scalars(
                select(RecordRow)
                .where(
                    RecordRow.ledger_id == ledger_id,
                    RecordRow.kind == "ORDINARY",
                    RecordRow.entry_type == "EXPENSE",
                    RecordRow.status == "APPROVED",
                )
                .order_by(RecordRow.occurred_at, RecordRow.id)
            ).all()
            items = []
            for root in roots:
                balances = _balances(db, root)
                items.append(
                    {
                        "root_record_id": str(root.id),
                        "root_version": root.version,
                        "adjustment_version": root.adjustment_version,
                        "settlement_version": root.settlement_version,
                        "effective_amount": format_amount(_effective_amount(db, root)),
                        "payer_user_id": str(root.payer_user_id),
                        "active_settlement_count": _active_count(db, root.id),
                        "balances": [
                            {
                                "user_id": str(item.user_id),
                                "target_amount": format_amount(item.target_cents),
                                "paid_amount": format_amount(item.paid_cents),
                                "refunded_amount": format_amount(item.refunded_cents),
                                "balance_amount": format_amount(item.balance_cents),
                            }
                            for item in balances.values()
                        ],
                    }
                )
            return _page(items, 1, len(items) or 1, len(items))

    def preview(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        root_id: UUID,
        basis: SourceBasis,
    ) -> Payload:
        with self._sessions.begin() as db:
            _, context = _authorized_write(db, info, token, ledger_id, epoch)
            context.require_admin()
            context.require_open()
            root = _source_root(db, ledger_id, root_id)
            self._check_basis(root, basis)
            return self._preview_payload(db, root)

    def _check_basis(self, root: RecordRow, basis: SourceBasis) -> None:
        if (
            basis.expected_root_version != root.version
            or basis.expected_adjustment_version != root.adjustment_version
            or basis.expected_settlement_version != root.settlement_version
        ):
            raise DomainError("SOURCE_SETTLEMENT_CONFLICT")

    def _preview_payload(self, db: Session, root: RecordRow) -> Payload:
        balances = _balances(db, root)
        plan = plan_settlements(root.payer_user_id, balances)
        return {
            "root_record_id": str(root.id),
            "root_version": root.version,
            "adjustment_version": root.adjustment_version,
            "settlement_version": root.settlement_version,
            "effective_amount": format_amount(_effective_amount(db, root)),
            "active_settlement_count": _active_count(db, root.id),
            "balances": [
                {
                    "user_id": str(item.user_id),
                    "target_amount": format_amount(item.target_cents),
                    "paid_amount": format_amount(item.paid_cents),
                    "refunded_amount": format_amount(item.refunded_cents),
                    "balance_amount": format_amount(item.balance_cents),
                }
                for item in balances.values()
            ],
            "planned_settlements": [
                {
                    "payer_user_id": str(payer),
                    "payee_user_id": str(payee),
                    "amount": format_amount(amount),
                }
                for payer, payee, amount in plan
            ],
        }

    def generate(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        root_id: UUID,
        key: UUID,
        basis: SourceBasis,
    ) -> tuple[Payload, bool]:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            context.require_admin()
            context.require_open()
            root = _source_root(db, ledger_id, root_id, lock=True)
            creation = Creation(
                "generate_settlements",
                f"{ledger_id}:{user.id}",
                key,
                fingerprint(
                    {
                        "root_record_id": str(root.id),
                        "root_version": basis.expected_root_version,
                        "adjustment_version": basis.expected_adjustment_version,
                        "settlement_version": basis.expected_settlement_version,
                    }
                ),
            )
            prior = creation.find(db)
            if prior is not None:
                return prior, True
            self._check_basis(root, basis)
            if _active_count(db, root.id) > 0:
                raise DomainError("SOURCE_SETTLEMENT_ACTIVE")
            balances = _balances(db, root)
            plan = plan_settlements(root.payer_user_id, balances)
            if not plan:
                raise DomainError("NO_OUTSTANDING_BALANCE")
            number = (
                db.scalar(
                    select(func.max(SettlementGeneration.generation_number)).where(
                        SettlementGeneration.root_record_id == root.id
                    )
                )
                or 0
            ) + 1
            now = now_utc()
            generation = SettlementGeneration(
                id=uuid4(),
                ledger_id=ledger_id,
                root_record_id=root.id,
                generation_number=number,
                actor_user_id=user.id,
                root_version=root.version,
                adjustment_version=root.adjustment_version,
                settlement_version=root.settlement_version,
                created_at=now,
                request_id=db.info.get("request_id"),
            )
            db.add(generation)
            db.flush()
            for payer, payee, amount in plan:
                settlement = SettlementRow(
                    id=uuid4(),
                    generation_id=generation.id,
                    ledger_id=ledger_id,
                    root_record_id=root.id,
                    payer_user_id=payer,
                    payee_user_id=payee,
                    amount_cents=amount,
                    status=SettlementStatus.PENDING_PAYMENT.value,
                    version=1,
                    payment_mark_round=0,
                    created_at=now,
                    updated_at=now,
                )
                db.add(settlement)
                db.flush()
                _event(
                    db,
                    settlement,
                    "GENERATED",
                    user.id,
                    before=None,
                    reason=None,
                    now=now,
                )
            root.settlement_version += 1
            payload = _generation_payload(db, generation)
            creation.complete(db, payload)
            return payload, False

    def get_generation(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, generation_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            generation = db.scalar(
                select(SettlementGeneration).where(
                    SettlementGeneration.id == generation_id,
                    SettlementGeneration.ledger_id == ledger_id,
                )
            )
            if generation is None:
                raise DomainError("RESOURCE_NOT_FOUND")
            return _generation_payload(db, generation)

    # -- settlement queries and actions --------------------------------

    def list(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        query: SettlementQuery,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            filters = [SettlementRow.ledger_id == ledger_id]
            if query.status is not None:
                filters.append(SettlementRow.status == query.status)
            if query.root_record_id is not None:
                filters.append(SettlementRow.root_record_id == query.root_record_id)
            total = db.scalar(
                select(func.count()).select_from(SettlementRow).where(*filters)
            )
            order = self._order(query.sort)
            rows = db.scalars(
                select(SettlementRow)
                .where(*filters)
                .order_by(*order)
                .offset((query.page - 1) * query.page_size)
                .limit(query.page_size)
            ).all()
            return _page(
                [_settlement_summary(row) for row in rows],
                query.page,
                query.page_size,
                total,
            )

    @staticmethod
    def _order(sort: str) -> tuple:
        allowed = {
            "created_at": SettlementRow.created_at,
            "id": SettlementRow.id,
        }
        order = []
        used = set()
        for part in sort.split(","):
            key = part.removeprefix("-")
            if key not in allowed or key in used:
                raise invalid("sort")
            column = allowed[key]
            order.append(column.desc() if part.startswith("-") else column.asc())
            used.add(key)
        if "id" not in used:
            order.append(SettlementRow.id.desc())
        return tuple(order)

    def get(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, settlement_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            return _settlement_summary(_settlement_row(db, ledger_id, settlement_id))

    def mark_paid(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        settlement_id: UUID,
        expected_version: int,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            context.require_open()
            row = _settlement_row(db, ledger_id, settlement_id, lock=True)
            domain = self._domain(row)
            updated = domain.mark_paid(user.id, expected_version)
            now = now_utc()
            row.status = updated.status.value
            row.version = updated.version
            row.payment_mark_round = updated.payment_mark_round
            row.paid_at = now
            row.updated_at = now
            _close_pending(
                db, row, user.id, RequestKind.CANCEL_SETTLEMENT, "PAYMENT_MARKED", now
            )
            self._bump_source(db, row.root_record_id)
            _event(
                db,
                row,
                "PAYMENT_MARKED",
                user.id,
                before=domain.status.value,
                reason=None,
                now=now,
            )
            return _settlement_summary(row)

    def confirm_receipt(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        settlement_id: UUID,
        expected_version: int,
        expected_round: int,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            context.require_open()
            row = _settlement_row(db, ledger_id, settlement_id, lock=True)
            domain = self._domain(row)
            updated = domain.confirm_receipt(user.id, expected_version, expected_round)
            now = now_utc()
            row.status = updated.status.value
            row.version = updated.version
            row.confirmed_at = now
            row.updated_at = now
            _close_pending(
                db,
                row,
                user.id,
                RequestKind.REVOKE_PAYMENT_MARK,
                "RECEIPT_CONFIRMED",
                now,
            )
            self._bump_source(db, row.root_record_id)
            _event(
                db,
                row,
                "RECEIPT_CONFIRMED",
                user.id,
                before=domain.status.value,
                reason=None,
                now=now,
            )
            return _settlement_summary(row)

    def report_not_received(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        settlement_id: UUID,
        expected_version: int,
        expected_round: int,
        reason: str,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            context.require_open()
            row = _settlement_row(db, ledger_id, settlement_id, lock=True)
            domain = self._domain(row)
            updated = domain.report_not_received(
                user.id, expected_version, expected_round, reason
            )
            now = now_utc()
            row.version = updated.version
            row.updated_at = now
            _event(
                db,
                row,
                "NOT_RECEIVED_REPORTED",
                user.id,
                before=domain.status.value,
                reason=reason,
                now=now,
            )
            return _settlement_summary(row)

    def append_note(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        settlement_id: UUID,
        expected_version: int,
        reason: str,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            context.require_open()
            row = _settlement_row(db, ledger_id, settlement_id, lock=True)
            domain = self._domain(row)
            updated = domain.append_note(user.id, expected_version, reason)
            row.version = updated.version
            row.updated_at = now_utc()
            _event(
                db,
                row,
                "CORRECTION_NOTE",
                user.id,
                before=domain.status.value,
                reason=reason,
                now=row.updated_at,
            )
            return _settlement_summary(row)

    @staticmethod
    def _domain(row: SettlementRow) -> Settlement:
        return Settlement(
            row.id,
            row.ledger_id,
            row.root_record_id,
            row.generation_id,
            row.payer_user_id,
            row.payee_user_id,
            row.amount_cents,
            SettlementStatus(row.status),
            row.version,
            row.payment_mark_round,
        )

    @staticmethod
    def _bump_source(db: Session, root_id: UUID) -> None:
        root = db.get(RecordRow, root_id, with_for_update=True)
        if root is not None:
            root.settlement_version += 1

    # -- attached requests ---------------------------------------------

    def request_cancellation(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        settlement_id: UUID,
        key: UUID,
        reason: str,
    ) -> tuple[Payload, bool]:
        return self._create_request(
            info,
            token,
            epoch,
            ledger_id,
            settlement_id,
            key,
            RequestKind.CANCEL_SETTLEMENT,
            reason,
            admin=True,
        )

    def request_revocation(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        settlement_id: UUID,
        key: UUID,
        reason: str,
    ) -> tuple[Payload, bool]:
        return self._create_request(
            info,
            token,
            epoch,
            ledger_id,
            settlement_id,
            key,
            RequestKind.REVOKE_PAYMENT_MARK,
            reason,
            admin=False,
        )

    def _create_request(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        settlement_id: UUID,
        key: UUID,
        kind: RequestKind,
        reason: str,
        *,
        admin: bool,
    ) -> tuple[Payload, bool]:
        if not reason.strip() or len(reason) > 500:
            raise invalid("reason")
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            context.require_open()
            row = _settlement_row(db, ledger_id, settlement_id, lock=True)
            if admin:
                context.require_admin()
                if row.status != SettlementStatus.PENDING_PAYMENT.value:
                    raise DomainError("SETTLEMENT_STATE_CONFLICT")
                decider = row.payer_user_id
                target_round = 0
            else:
                if user.id != row.payer_user_id:
                    raise DomainError("FORBIDDEN")
                if row.status != SettlementStatus.PENDING_RECEIPT.value:
                    raise DomainError("SETTLEMENT_STATE_CONFLICT")
                decider = row.payee_user_id
                target_round = row.payment_mark_round
            creation = Creation(
                f"request_{kind.value.lower()}",
                f"{ledger_id}:{user.id}",
                key,
                fingerprint(
                    {
                        "settlement_id": str(row.id),
                        "kind": kind.value,
                        "reason": reason,
                        "target_payment_round": target_round,
                        "settlement_version": row.version,
                    }
                ),
            )
            prior = creation.find(db)
            if prior is not None:
                return prior, True
            existing = db.scalar(
                select(SettlementRequest.id).where(
                    SettlementRequest.settlement_id == row.id,
                    SettlementRequest.kind == kind.value,
                    SettlementRequest.status == RequestStatus.PENDING.value,
                )
            )
            if existing is not None:
                raise DomainError("REQUEST_STATE_CONFLICT")
            now = now_utc()
            row.version += 1
            row.updated_at = now
            request = SettlementRequest(
                id=uuid4(),
                settlement_id=row.id,
                kind=kind.value,
                status=RequestStatus.PENDING.value,
                initiator_user_id=user.id,
                decider_user_id=decider,
                target_payment_round=target_round,
                settlement_version=row.version,
                version=1,
                reason=reason,
                created_at=now,
            )
            db.add(request)
            db.flush()
            _event(
                db,
                row,
                f"{kind.value}_REQUESTED",
                user.id,
                before=row.status,
                reason=reason,
                now=now,
            )
            _request_event(db, request, row, user.id, now, created=True)
            payload = _request_payload(request)
            creation.complete(db, payload)
            return payload, False

    def list_requests(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        query: RequestQuery,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            filters = [
                SettlementRequest.settlement_id.in_(
                    select(SettlementRow.id).where(SettlementRow.ledger_id == ledger_id)
                )
            ]
            if query.status is not None:
                filters.append(SettlementRequest.status == query.status)
            if query.kind is not None:
                filters.append(SettlementRequest.kind == query.kind)
            if query.settlement_id is not None:
                filters.append(SettlementRequest.settlement_id == query.settlement_id)
            total = db.scalar(
                select(func.count()).select_from(SettlementRequest).where(*filters)
            )
            rows = db.scalars(
                select(SettlementRequest)
                .where(*filters)
                .order_by(
                    SettlementRequest.created_at.desc(), SettlementRequest.id.desc()
                )
                .offset((query.page - 1) * query.page_size)
                .limit(query.page_size)
            ).all()
            return _page(
                [_request_payload(row) for row in rows],
                query.page,
                query.page_size,
                total,
            )

    def get_request(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        request_id: UUID,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            request = self._request_row(db, ledger_id, request_id)
            return _request_payload(request)

    @staticmethod
    def _request_row(
        db: Session, ledger_id: UUID, request_id: UUID, *, lock: bool = False
    ) -> SettlementRequest:
        statement = (
            select(SettlementRequest)
            .join(SettlementRow, SettlementRow.id == SettlementRequest.settlement_id)
            .where(
                SettlementRequest.id == request_id,
                SettlementRow.ledger_id == ledger_id,
            )
        )
        if lock:
            statement = statement.with_for_update()
        row = db.scalar(statement)
        if row is None:
            raise DomainError("RESOURCE_NOT_FOUND")
        return row

    def decide(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        request_id: UUID,
        command: Decision,
    ) -> Payload | None:
        """Return None when an inapplicable request was closed and committed."""
        with self._sessions.begin() as db:
            user, context = _authorized_write(db, info, token, ledger_id, epoch)
            context.require_open()
            request = self._request_row(db, ledger_id, request_id, lock=True)
            row = _settlement_row(db, ledger_id, request.settlement_id, lock=True)
            if request.status != RequestStatus.PENDING.value:
                raise DomainError("REQUEST_STATE_CONFLICT")
            if user.id != request.decider_user_id:
                raise DomainError("FORBIDDEN")
            if command.expected_request_version != request.version:
                raise DomainError("VERSION_CONFLICT", field="expected_request_version")
            if command.expected_settlement_version != row.version:
                raise DomainError(
                    "VERSION_CONFLICT", field="expected_settlement_version"
                )
            if not command.approve and (
                command.reason is None
                or not command.reason.strip()
                or len(command.reason) > 500
            ):
                raise invalid("reason")
            now = now_utc()
            if request.kind == RequestKind.CANCEL_SETTLEMENT.value:
                initiator = db.get(User, request.initiator_user_id)
                initiator_is_admin = (
                    db.scalar(
                        select(Membership.role).where(
                            Membership.ledger_id == ledger_id,
                            Membership.user_id == request.initiator_user_id,
                            Membership.state == "ACTIVE",
                        )
                    )
                    == "ADMIN"
                )
                if (
                    initiator is None
                    or initiator.status != "ENABLED"
                    or not initiator_is_admin
                ):
                    _close_for_lost_authority(db, request, row, user.id, now)
                    return None

            approved = command.approve
            before = row.status
            if approved:
                if request.kind == RequestKind.CANCEL_SETTLEMENT.value:
                    updated = self._domain(row).cancel(row.version)
                else:
                    updated = self._domain(row).revoke_payment_mark(
                        row.version, request.target_payment_round
                    )
                row.status = updated.status.value
                row.version = updated.version
                row.updated_at = now
                if updated.status is SettlementStatus.CANCELLED:
                    row.cancelled_at = now
                if request.kind == RequestKind.REVOKE_PAYMENT_MARK.value:
                    row.paid_at = None
                request.status = RequestStatus.APPROVED.value
                self._bump_source(db, row.root_record_id)
            else:
                request.status = RequestStatus.REJECTED.value
                row.version += 1
                row.updated_at = now
            request.decided_at = now
            request.decision_reason = command.reason
            request.version += 1
            _event(
                db,
                row,
                f"{request.kind}_DECIDED",
                user.id,
                before=before,
                reason=command.reason,
                now=now,
            )
            _request_event(db, request, row, user.id, now)
            return {
                "request": _request_payload(request),
                "settlement": _settlement_summary(row),
                "approved": approved,
            }

    # -- history --------------------------------------------------------

    def events(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, settlement_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            _settlement_row(db, ledger_id, settlement_id)
            rows = db.scalars(
                select(SettlementEvent)
                .where(SettlementEvent.settlement_id == settlement_id)
                .order_by(SettlementEvent.created_at.desc(), SettlementEvent.id.desc())
            ).all()
            return _page(
                [
                    {
                        "id": str(event.id),
                        "settlement_id": str(event.settlement_id),
                        "event_type": event.kind,
                        "actor_user_id": str(event.actor_user_id),
                        "status_before": event.status_before,
                        "status_after": event.status_after,
                        "version": event.version,
                        "reason": event.reason,
                        "created_at": timestamp(event.created_at),
                    }
                    for event in rows
                ],
                1,
                len(rows) or 1,
                len(rows),
            )
