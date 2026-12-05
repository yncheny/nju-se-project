"""Read-only personal action projection from current business facts."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    String,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    null,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.orm import sessionmaker

from shared_ledger.domain.errors import invalid
from shared_ledger.storage.models import (
    Invitation,
    Ledger,
    Membership,
    MembershipEpisode,
    Record,
    RecordEvent,
    Settlement,
    SettlementEvent,
    SettlementRequest,
    User,
)

from .access import visible_ledgers
from .common import Payload, RequestInfo, now_utc, timestamp
from .identity import authorized

ACTION_CODES = {
    "INVITATION_ACCEPT": ("ACCEPT", "DECLINE"),
    "INVITATION_REVIEW": ("CONFIRM_JOIN", "REJECT_JOIN"),
    "RECORD_CONFIRM": ("CONFIRM_CONTENT", "WITHDRAW"),
    "RECORD_REVIEW": ("APPROVE", "REJECT"),
    "SETTLEMENT_PAY": ("MARK_PAID",),
    "SETTLEMENT_RECEIVE": ("CONFIRM_RECEIPT", "REPORT_NOT_RECEIVED"),
    "SETTLEMENT_REQUEST_DECIDE": ("APPROVE_REQUEST", "REJECT_REQUEST"),
}


@dataclass(frozen=True, slots=True)
class PendingScope:
    type: str | None = None
    ledger_id: UUID | None = None

    def filters(self, actions) -> list:
        filters = []
        if self.type is not None:
            filters.append(actions.c.type == self.type)
        if self.ledger_id is not None:
            filters.append(actions.c.ledger_id == self.ledger_id)
        return filters


def _action(
    source,
    action_type,
    object_type,
    *,
    created_at,
    ledger_id=None,
    content_version=None,
    payment_round=None,
    settlement_version=None,
    label=None,
    waiting=None,
):
    return select(
        literal(action_type).label("type"),
        literal(object_type).label("object_type"),
        source.id.label("object_id"),
        (ledger_id if ledger_id is not None else source.ledger_id).label("ledger_id"),
        created_at.label("created_at"),
        source.version.label("version"),
        (
            content_version if content_version is not None else cast(null(), BigInteger)
        ).label("content_version"),
        (
            payment_round if payment_round is not None else cast(null(), BigInteger)
        ).label("payment_mark_round"),
        (
            settlement_version
            if settlement_version is not None
            else cast(null(), BigInteger)
        ).label("settlement_version"),
        (label if label is not None else cast(null(), String)).label("label"),
        (waiting if waiting is not None else cast(null(), String)).label(
            "waiting_reason"
        ),
    ).select_from(source)


def _effective_membership(ledger_id, user_id, *, admin: bool = False):
    conditions = [
        Membership.ledger_id == ledger_id,
        Membership.user_id == user_id,
        Membership.state == "ACTIVE",
        MembershipEpisode.exited_at.is_(None),
        User.status == "ENABLED",
    ]
    if admin:
        conditions.append(Membership.role == "ADMIN")
    return exists(
        select(Membership.id)
        .join(MembershipEpisode, MembershipEpisode.membership_id == Membership.id)
        .join(User, User.id == Membership.user_id)
        .where(*conditions)
    )


def _actions(user_id: UUID, ledger_id: UUID | None):
    visible = visible_ledgers(user_id).where(Ledger.status == "OPEN")
    if ledger_id is not None:
        visible = visible.where(Ledger.id == ledger_id)
    visible = visible.add_columns(Membership.role).cte("pending_visible")
    invitation = Invitation
    record = Record
    settlement = Settlement
    request = SettlementRequest
    invitee_available = exists(
        select(User.id).where(
            User.id == invitation.invitee_user_id, User.status == "ENABLED"
        )
    )
    invitee_not_joined = ~exists(
        select(Membership.id).where(
            Membership.ledger_id == invitation.ledger_id,
            Membership.user_id == invitation.invitee_user_id,
            Membership.state == "ACTIVE",
        )
    )
    incoming = (
        _action(
            invitation,
            "INVITATION_ACCEPT",
            "INVITATION",
            created_at=invitation.created_at,
            label=invitation.ledger_name_snapshot,
        )
        .join(Ledger, Ledger.id == invitation.ledger_id)
        .where(
            Ledger.status == "OPEN",
            invitation.invitee_user_id == user_id,
            invitation.status == "PENDING_ACCEPTANCE",
            invitee_not_joined,
        )
    )
    if ledger_id is not None:
        incoming = incoming.where(invitation.ledger_id == ledger_id)
    review_invitation = (
        _action(
            invitation,
            "INVITATION_REVIEW",
            "INVITATION",
            created_at=invitation.accepted_at,
            label=invitation.invitee_nickname_snapshot,
        )
        .join(visible, visible.c.ledger_id == invitation.ledger_id)
        .where(
            visible.c.role == "ADMIN",
            invitation.status == "PENDING_CONFIRMATION",
            invitee_available,
            invitee_not_joined,
        )
    )

    record_time = func.coalesce(
        select(func.max(RecordEvent.created_at))
        .where(
            RecordEvent.record_id == record.id,
            RecordEvent.content_version == record.content_version,
            RecordEvent.kind.in_(
                ("SUBMITTED", "RESUBMITTED", "CONTENT_EDITED", "SPLIT_REVISED")
            ),
        )
        .scalar_subquery(),
        record.created_at,
    )
    waiting = record.confirmation_status == "REQUIRED"
    confirm_record = (
        _action(
            record,
            "RECORD_CONFIRM",
            "RECORD",
            created_at=record_time,
            content_version=record.content_version,
            label=record.category_code,
        )
        .join(visible, visible.c.ledger_id == record.ledger_id)
        .where(
            record.status == "PENDING_REVIEW",
            waiting,
            record.submitted_by_user_id == user_id,
        )
    )
    review_record = (
        _action(
            record,
            "RECORD_REVIEW",
            "RECORD",
            created_at=record_time,
            content_version=record.content_version,
            label=record.category_code,
            waiting=case((waiting, "CONTENT_CONFIRMATION_REQUIRED")),
        )
        .join(visible, visible.c.ledger_id == record.ledger_id)
        .where(
            record.status == "PENDING_REVIEW",
            visible.c.role == "ADMIN",
        )
    )
    payment_time = func.coalesce(
        select(func.max(SettlementEvent.created_at))
        .where(
            SettlementEvent.settlement_id == settlement.id,
            SettlementEvent.kind == "REVOKE_PAYMENT_MARK_DECIDED",
            SettlementEvent.status_before == "PENDING_RECEIPT",
            SettlementEvent.status_after == "PENDING_PAYMENT",
        )
        .scalar_subquery(),
        settlement.created_at,
    )
    pay = (
        _action(
            settlement,
            "SETTLEMENT_PAY",
            "SETTLEMENT",
            created_at=payment_time,
            payment_round=settlement.payment_mark_round,
        )
        .join(visible, visible.c.ledger_id == settlement.ledger_id)
        .where(
            settlement.status == "PENDING_PAYMENT",
            settlement.payer_user_id == user_id,
        )
    )
    receive = (
        _action(
            settlement,
            "SETTLEMENT_RECEIVE",
            "SETTLEMENT",
            created_at=func.coalesce(settlement.paid_at, settlement.created_at),
            payment_round=settlement.payment_mark_round,
        )
        .join(visible, visible.c.ledger_id == settlement.ledger_id)
        .where(
            settlement.status == "PENDING_RECEIPT",
            settlement.payee_user_id == user_id,
        )
    )
    decide = (
        _action(
            request,
            "SETTLEMENT_REQUEST_DECIDE",
            "SETTLEMENT_REQUEST",
            created_at=request.created_at,
            ledger_id=settlement.ledger_id,
            payment_round=settlement.payment_mark_round,
            settlement_version=settlement.version,
            label=request.kind,
        )
        .join(settlement, settlement.id == request.settlement_id)
        .join(visible, visible.c.ledger_id == settlement.ledger_id)
        .where(
            request.status == "PENDING",
            request.decider_user_id == user_id,
            or_(
                and_(
                    request.kind == "CANCEL_SETTLEMENT",
                    settlement.status == "PENDING_PAYMENT",
                    settlement.payer_user_id == user_id,
                    _effective_membership(
                        settlement.ledger_id, request.initiator_user_id, admin=True
                    ),
                ),
                and_(
                    request.kind == "REVOKE_PAYMENT_MARK",
                    settlement.status == "PENDING_RECEIPT",
                    request.target_payment_round == settlement.payment_mark_round,
                    settlement.payee_user_id == user_id,
                    settlement.payer_user_id == request.initiator_user_id,
                    _effective_membership(
                        settlement.ledger_id, request.initiator_user_id
                    ),
                ),
            ),
        )
    )
    actions = union_all(
        incoming, review_invitation, confirm_record, review_record, pay, receive, decide
    ).subquery()
    key = func.md5(
        func.concat_ws(
            ":",
            actions.c.type,
            actions.c.object_id,
            func.coalesce(
                actions.c.content_version,
                actions.c.payment_mark_round,
                actions.c.version,
            ),
        )
    )
    return select(actions, key.label("key")).subquery()


def _order(sort: str, columns) -> tuple:
    parts = sort.split(",")
    fields = [part.removeprefix("-") for part in parts]
    if len(set(fields)) != len(fields) or not set(fields) <= {"created_at", "key"}:
        raise invalid("sort")
    order = [
        columns[field].desc() if part.startswith("-") else columns[field].asc()
        for part, field in zip(parts, fields, strict=True)
    ]
    if "key" not in fields:
        order.append(columns.key.desc())
    return tuple(order)


def _item(row) -> Payload:
    path = f"/ledgers/{row.ledger_id}"
    if row.type == "INVITATION_ACCEPT":
        path = f"/me/invitations/{row.object_id}"
    else:
        resource = {
            "INVITATION": "invitations",
            "RECORD": "records",
            "SETTLEMENT": "settlements",
            "SETTLEMENT_REQUEST": "settlement-requests",
        }[row.object_type]
        path = f"{path}/{resource}/{row.object_id}"
        if row.type == "RECORD_CONFIRM":
            path += "/change-review"
    return {
        "key": row.key,
        "type": row.type,
        "ledger_id": str(row.ledger_id),
        "object_type": row.object_type,
        "object_id": str(row.object_id),
        "created_at": timestamp(row.created_at),
        "version": row.version,
        "content_version": row.content_version,
        "payment_mark_round": row.payment_mark_round,
        "settlement_version": row.settlement_version,
        "summary": {"label": row.label} if row.label is not None else {},
        "action_codes": ("REJECT",) if row.waiting_reason else ACTION_CODES[row.type],
        "waiting_reason": row.waiting_reason,
        "target_uri": "/api/v1" + path,
    }


class PendingActionService:
    def __init__(self, sessions: sessionmaker) -> None:
        self._sessions = sessions

    def list(
        self,
        info: RequestInfo,
        token: str | None,
        scope: PendingScope,
        *,
        page: int,
        page_size: int,
        sort: str,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            actions = _actions(user.id, scope.ledger_id)
            filtered = select(actions).where(*scope.filters(actions)).cte()
            offset = (page - 1) * page_size
            selected = (
                select(filtered)
                .order_by(*_order(sort, filtered.c))
                .offset(offset)
                .limit(page_size)
                .subquery()
            )
            total = select(func.count().label("total")).select_from(filtered).subquery()
            rows = db.execute(
                select(selected, total.c.total)
                .select_from(total)
                .outerjoin(selected, true())
                .order_by(*_order(sort, selected.c))
            ).all()
            size = rows[0].total
            return {
                "items": [_item(row) for row in rows if row.key is not None],
                "page": page,
                "page_size": page_size,
                "total": size,
                "has_next": offset + page_size < size,
            }

    def summary(
        self, info: RequestInfo, token: str | None, scope: PendingScope
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            actions = _actions(user.id, scope.ledger_id)
            counts = dict.fromkeys(ACTION_CODES, 0)
            counts.update(
                db.execute(
                    select(actions.c.type, func.count())
                    .where(*scope.filters(actions))
                    .group_by(actions.c.type)
                ).all()
            )
            return {
                "type": scope.type,
                "ledger_id": str(scope.ledger_id) if scope.ledger_id else None,
                "counts": counts,
                "total": sum(counts.values()),
                "calculated_at": timestamp(now_utc()),
            }
