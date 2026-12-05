"""Member-scoped, read-only projection over committed business events."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    String,
    Uuid,
    case,
    cast,
    func,
    literal,
    null,
    select,
    true,
    union_all,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session, sessionmaker

from shared_ledger.domain.errors import DomainError, invalid
from shared_ledger.domain.money import format_amount
from shared_ledger.storage.models import (
    Budget,
    BudgetThresholdEvent,
    Invitation,
    InvitationEvent,
    LedgerEvent,
    Record,
    RecordContentVersion,
    RecordEvent,
    Settlement,
    SettlementEvent,
    SettlementGeneration,
)

from .access import load_guarded_context
from .common import Payload, RequestInfo, timestamp
from .identity import authorized

_LEDGER_KINDS = {
    "LEDGER": {
        "LEDGER_CREATED": "CREATED",
        "LEDGER_UPDATED": "UPDATED",
        "LEDGER_CLOSED": "CLOSED",
    },
    "MEMBERSHIP": {
        "MEMBER_JOINED": "JOINED",
        "MEMBER_ROLE_CHANGED": "ROLE_CHANGED",
        "MEMBER_EXITED": "EXITED",
    },
    "SETTLEMENT_REQUEST": {
        f"SETTLEMENT_REQUEST_{code}": code
        for code in ("CREATED", "APPROVED", "REJECTED", "CLOSED")
    },
    "BUDGET": {
        "BUDGET_CREATED": "CREATED",
        "BUDGET_LIMIT_CHANGED": "LIMIT_CHANGED",
        "BUDGET_DISABLED": "DISABLED",
    },
}
_INVITATION_KINDS = {
    "INVITED": "CREATED",
    "ACCEPTED": "ACCEPTED",
    "CONFIRMED": "COMPLETED",
    "DECLINED": "INVALIDATED",
    "WITHDREW": "INVALIDATED",
    "CANCELLED": "INVALIDATED",
    "REJECTED": "INVALIDATED",
    "INVALIDATED": "INVALIDATED",
}
_EVENT_TYPES = {name: set(kinds.values()) for name, kinds in _LEDGER_KINDS.items()}
_EVENT_TYPES["BUDGET"].add("THRESHOLD_REACHED")
_EVENT_TYPES.update(
    INVITATION=set(_INVITATION_KINDS.values()),
    RECORD={
        "SUBMITTED",
        "CONTENT_EDITED",
        "SPLIT_REVISED",
        "CONTENT_CONFIRMED",
        "APPROVED",
        "REJECTED",
        "WITHDRAWN",
        "RESUBMITTED",
        "VOIDED",
    },
    SETTLEMENT_GENERATION={"GENERATED"},
    SETTLEMENT={
        "GENERATED",
        "PAYMENT_MARKED",
        "RECEIPT_CONFIRMED",
        "NOT_RECEIVED_REPORTED",
        "CORRECTION_NOTE",
        "CANCEL_SETTLEMENT_REQUESTED",
        "CANCEL_SETTLEMENT_DECIDED",
        "CANCEL_SETTLEMENT_CLOSED",
        "REVOKE_PAYMENT_MARK_REQUESTED",
        "REVOKE_PAYMENT_MARK_DECIDED",
    },
)

_LABELS = {
    "CREATED": "创建",
    "UPDATED": "修改",
    "CLOSED": "关闭",
    "JOINED": "成员加入",
    "ROLE_CHANGED": "调整角色",
    "EXITED": "成员退出",
    "ACCEPTED": "接受邀请",
    "COMPLETED": "确认加入",
    "INVALIDATED": "邀请失效",
    "SUBMITTED": "提交收支",
    "CONTENT_EDITED": "修改内容",
    "SPLIT_REVISED": "修改分摊",
    "CONTENT_CONFIRMED": "确认内容",
    "APPROVED": "通过",
    "REJECTED": "驳回",
    "WITHDRAWN": "撤回",
    "RESUBMITTED": "重新提交",
    "VOIDED": "作废",
    "GENERATED": "生成结算",
    "PAYMENT_MARKED": "标记已付款",
    "RECEIPT_CONFIRMED": "确认收款",
    "NOT_RECEIVED_REPORTED": "报告未收款",
    "CORRECTION_NOTE": "追加纠错说明",
    "CANCEL_SETTLEMENT_REQUESTED": "申请取消结算",
    "CANCEL_SETTLEMENT_DECIDED": "处理取消申请",
    "CANCEL_SETTLEMENT_CLOSED": "取消申请关闭",
    "REVOKE_PAYMENT_MARK_REQUESTED": "申请撤销付款标记",
    "REVOKE_PAYMENT_MARK_DECIDED": "处理撤销标记申请",
    "LIMIT_CHANGED": "调整预算额度",
    "DISABLED": "停用预算",
    "THRESHOLD_REACHED": "达到预算阈值",
}


@dataclass(frozen=True, slots=True)
class EventQuery:
    page: int = 1
    page_size: int = 20
    actor_user_id: UUID | None = None
    object_type: str | None = None
    object_id: UUID | None = None
    event_type: str | None = None
    created_from: datetime | None = None
    created_before: datetime | None = None
    sort: str = "-created_at,-id"

    def validate(self) -> None:
        if self.object_type is not None and self.object_type not in _EVENT_TYPES:
            raise invalid("object_type")
        allowed = (
            _EVENT_TYPES[self.object_type]
            if self.object_type
            else set().union(*_EVENT_TYPES.values())
        )
        if self.event_type is not None and self.event_type not in allowed:
            raise invalid("event_type")
        if (
            self.created_from is not None
            and self.created_before is not None
            and self.created_from >= self.created_before
        ):
            raise invalid("created_before")

    def order_by(self, columns) -> tuple:
        parts = self.sort.split(",")
        names = [part.removeprefix("-") for part in parts]
        if len(set(names)) != len(names) or not set(names) <= {"created_at", "id"}:
            raise invalid("sort")
        order = [
            columns[name].desc() if part.startswith("-") else columns[name].asc()
            for name, part in zip(names, parts, strict=True)
        ]
        if "id" not in names:
            order.append(columns.id.desc())
        return tuple(order)


def _event_columns(
    event,
    ledger_id,
    object_type,
    object_id,
    event_type,
    *,
    created_at=None,
    actor=None,
    before=None,
    after=None,
    version=None,
    reason=None,
    data=None,
):
    """Common SQL shape; cast missing values for PostgreSQL's UNION type resolution."""
    return select(
        event.id.label("id"),
        ledger_id.label("ledger_id"),
        (literal(object_type) if isinstance(object_type, str) else object_type).label(
            "object_type"
        ),
        object_id.label("object_id"),
        (literal(event_type) if isinstance(event_type, str) else event_type).label(
            "event_type"
        ),
        (actor if actor is not None else event.actor_user_id).label("actor_user_id"),
        (created_at if created_at is not None else event.created_at).label(
            "created_at"
        ),
        event.request_id.label("request_id"),
        (before if before is not None else cast(null(), String)).label("status_before"),
        (after if after is not None else cast(null(), String)).label("status_after"),
        (version if version is not None else cast(null(), BigInteger)).label(
            "version_after"
        ),
        (reason if reason is not None else cast(null(), String)).label("reason"),
        (data if data is not None else cast(null(), JSONB)).label("data"),
    ).select_from(event)


def _ledger_events(ledger_id: UUID):
    event = LedgerEvent
    object_types = {
        kind: name for name, kinds in _LEDGER_KINDS.items() for kind in kinds
    }
    event_types = {
        kind: value for kinds in _LEDGER_KINDS.values() for kind, value in kinds.items()
    }
    object_id = case(
        (
            event.kind.in_(_LEDGER_KINDS["MEMBERSHIP"]),
            cast(event.payload["membership_id"].astext, Uuid),
        ),
        (
            event.kind.in_(_LEDGER_KINDS["SETTLEMENT_REQUEST"]),
            cast(event.payload["settlement_request_id"].astext, Uuid),
        ),
        (
            event.kind.in_(_LEDGER_KINDS["BUDGET"]),
            cast(event.payload["budget_id"].astext, Uuid),
        ),
        else_=event.ledger_id,
    )
    version = case(
        (
            event.kind.in_(_LEDGER_KINDS["MEMBERSHIP"]),
            cast(event.payload["membership_version"].astext, BigInteger),
        ),
        (
            event.kind.in_(_LEDGER_KINDS["SETTLEMENT_REQUEST"]),
            cast(event.payload["settlement_request_version"].astext, BigInteger),
        ),
        (
            event.kind.in_(_LEDGER_KINDS["BUDGET"]),
            cast(event.payload["budget_version"].astext, BigInteger),
        ),
        else_=event.ledger_version,
    )
    return _event_columns(
        event,
        event.ledger_id,
        case(object_types, value=event.kind),
        object_id,
        case(event_types, value=event.kind),
        before=event.payload["before"].astext,
        after=case(
            (event.kind == "LEDGER_CREATED", "OPEN"),
            (event.kind == "LEDGER_UPDATED", "OPEN"),
            else_=event.payload["after"].astext,
        ),
        version=version,
        reason=event.payload["reason"].astext,
        data=event.payload,
    ).where(event.ledger_id == ledger_id, event.kind.in_(object_types))


def _history(ledger_id: UUID):
    invitation = InvitationEvent
    record = RecordEvent
    settlement = SettlementEvent
    generation = SettlementGeneration
    budget = BudgetThresholdEvent
    return union_all(
        _ledger_events(ledger_id),
        _event_columns(
            invitation,
            Invitation.ledger_id,
            "INVITATION",
            invitation.invitation_id,
            case(_INVITATION_KINDS, value=invitation.kind),
            before=case(
                {
                    "ACCEPTED": "PENDING_ACCEPTANCE",
                    "CONFIRMED": "PENDING_CONFIRMATION",
                    "DECLINED": "PENDING_ACCEPTANCE",
                    "WITHDREW": "PENDING_CONFIRMATION",
                    "REJECTED": "PENDING_CONFIRMATION",
                },
                value=invitation.kind,
            ),
            after=case(
                {
                    "INVITED": "PENDING_ACCEPTANCE",
                    "ACCEPTED": "PENDING_CONFIRMATION",
                    "CONFIRMED": "COMPLETED",
                },
                value=invitation.kind,
                else_="INVALIDATED",
            ),
            version=invitation.version,
            reason=invitation.reason,
        )
        .join(Invitation, Invitation.id == invitation.invitation_id)
        .where(
            Invitation.ledger_id == ledger_id, invitation.kind.in_(_INVITATION_KINDS)
        ),
        _event_columns(
            record,
            Record.ledger_id,
            "RECORD",
            record.record_id,
            record.kind,
            before=record.status_before,
            after=record.status_after,
            version=record.version,
            reason=record.reason,
            data=func.jsonb_build_object(
                literal("content_version"),
                record.content_version,
                literal("root_record_id"),
                Record.root_record_id,
                literal("is_self_review"),
                record.is_self_review,
            ),
        )
        .join(Record, Record.id == record.record_id)
        .where(Record.ledger_id == ledger_id, record.kind.in_(_EVENT_TYPES["RECORD"])),
        _event_columns(
            settlement,
            Settlement.ledger_id,
            "SETTLEMENT",
            settlement.settlement_id,
            settlement.kind,
            before=settlement.status_before,
            after=settlement.status_after,
            version=settlement.version,
            reason=settlement.reason,
            data=func.jsonb_build_object(
                literal("generation_id"),
                Settlement.generation_id,
                literal("root_record_id"),
                Settlement.root_record_id,
                literal("payment_mark_round"),
                settlement.payment_mark_round,
            ),
        )
        .join(Settlement, Settlement.id == settlement.settlement_id)
        .where(
            Settlement.ledger_id == ledger_id,
            settlement.kind.in_(_EVENT_TYPES["SETTLEMENT"]),
        ),
        _event_columns(
            generation,
            generation.ledger_id,
            "SETTLEMENT_GENERATION",
            generation.id,
            "GENERATED",
            version=generation.generation_number,
            data=func.jsonb_build_object(
                literal("root_record_id"),
                generation.root_record_id,
                literal("root_version"),
                generation.root_version,
                literal("adjustment_version"),
                generation.adjustment_version,
                literal("settlement_version"),
                generation.settlement_version,
            ),
        ).where(generation.ledger_id == ledger_id),
        _event_columns(
            budget,
            Budget.ledger_id,
            "BUDGET",
            budget.budget_id,
            "THRESHOLD_REACHED",
            created_at=budget.triggered_at,
            actor=cast(null(), Uuid),
            version=budget.budget_version,
            data=func.jsonb_build_object(
                literal("threshold"),
                budget.threshold,
                literal("usage_cents"),
                budget.usage_cents,
                literal("limit_cents"),
                budget.limit_cents,
            ),
        )
        .join(Budget, Budget.id == budget.budget_id)
        .where(Budget.ledger_id == ledger_id),
    ).subquery()


def _id(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


def _summary(row) -> Payload:
    data = row.data or {}
    threshold = row.object_type == "BUDGET" and row.event_type == "THRESHOLD_REACHED"
    creates = (
        row.event_type in {"CREATED", "SUBMITTED", "GENERATED"}
        or row.event_type == "JOINED"
        and row.version_after == 1
    )
    return {
        "id": str(row.id),
        "ledger_id": str(row.ledger_id),
        "object_type": row.object_type,
        "object_id": str(row.object_id),
        "event_type": row.event_type,
        "actor_user_id": _id(row.actor_user_id),
        "system_actor": "BUDGET_EVALUATOR" if threshold else None,
        "created_at": timestamp(row.created_at),
        "result_code": data.get("result_code", "OK"),
        "status_before": row.status_before,
        "status_after": row.status_after,
        "version_before": row.version_after - 1
        if row.version_after and not creates and not threshold
        else None,
        "version_after": row.version_after,
        "request_id": _id(row.request_id),
        "summary": _LABELS[row.event_type],
    }


def _visible_record_version(content: Payload) -> Payload:
    safe = {
        key: content[key]
        for key in (
            "entry_type",
            "category_code",
            "occurred_at",
            "note",
            "correction_reason",
        )
        if key in content
    }
    for key, label in (
        ("amount_cents", "amount"),
        ("target_amount_cents", "target_amount"),
        ("base_effective_amount_cents", "base_effective_amount"),
        ("delta_cents", "delta_amount"),
    ):
        if key in content:
            safe[label] = format_amount(content[key])
    if (split := content.get("split")) is not None:
        safe["split"] = {
            "mode": split["mode"],
            "members": [
                {
                    "user_id": member["user_id"],
                    "amount": format_amount(member["amount_cents"]),
                    "weight": {
                        key: member["weight"][key]
                        for key in ("numerator", "denominator")
                    },
                }
                for member in split["members"]
            ],
        }
    return safe


def _record_changes(db: Session, row, version: int) -> Payload:
    old = db.get(RecordContentVersion, (row.object_id, version - 1))
    new = db.get(RecordContentVersion, (row.object_id, version))
    if old is None or new is None:
        return {}
    before, after = (
        _visible_record_version(old.content),
        _visible_record_version(new.content),
    )
    return {
        field: {"before": before.get(field), "after": after.get(field)}
        for field in sorted(before.keys() | after.keys())
        if before.get(field) != after.get(field)
    }


def _detail(db: Session, row) -> Payload:
    data = row.data or {}
    changes = data.get("changes", {})
    references = {
        key: data[key]
        for key in (
            "episode_id",
            "invitation_id",
            "settlement_id",
            "generation_id",
            "root_record_id",
            "user_id",
        )
        if data.get(key) is not None
    }
    facts = {
        key: data[key]
        for key in (
            "role",
            "is_self_review",
            "payment_mark_round",
            "target_payment_round",
            "request_kind",
            "root_version",
            "adjustment_version",
            "settlement_version",
        )
        if data.get(key) is not None
    }
    if row.event_type == "THRESHOLD_REACHED":
        facts.update(
            threshold={"80": "REACHED_80", "OVER": "EXCEEDED_100"}[data["threshold"]],
            usage_amount=format_amount(data["usage_cents"]),
            limit_amount=format_amount(data["limit_cents"]),
        )
    version = data.get("content_version")
    if version is not None and row.event_type in {
        "CONTENT_EDITED",
        "SPLIT_REVISED",
        "RESUBMITTED",
    }:
        changes = _record_changes(db, row, version)
    return {
        **_summary(row),
        "reason": row.reason,
        "changes": changes,
        "references": references,
        "facts": facts,
        "content_version": version,
    }


class LedgerHistoryService:
    def __init__(self, sessions: sessionmaker) -> None:
        self._sessions = sessions

    @staticmethod
    def _require_visible(
        db: Session, info: RequestInfo, token: str | None, ledger_id: UUID
    ) -> None:
        user = authorized(db, info, token)
        load_guarded_context(db, user.id, ledger_id, read=True).require_member()

    def list(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, query: EventQuery
    ) -> Payload:
        query.validate()
        with self._sessions.begin() as db:
            self._require_visible(db, info, token, ledger_id)
            events = _history(ledger_id)
            filters = [
                events.c[field] == value
                for field in ("actor_user_id", "object_type", "object_id", "event_type")
                if (value := getattr(query, field)) is not None
            ]
            if query.created_from is not None:
                filters.append(events.c.created_at >= query.created_from)
            if query.created_before is not None:
                filters.append(events.c.created_at < query.created_before)
            filtered = select(events).where(*filters).cte()
            offset = (query.page - 1) * query.page_size
            page = (
                select(filtered)
                .order_by(*query.order_by(filtered.c))
                .offset(offset)
                .limit(query.page_size)
                .subquery()
            )
            total = select(func.count().label("total")).select_from(filtered).subquery()
            rows = db.execute(
                select(page, total.c.total)
                .select_from(total)
                .outerjoin(page, true())
                .order_by(*query.order_by(page.c))
            ).all()
            size = rows[0].total
            return {
                "items": [_summary(row) for row in rows if row.id is not None],
                "page": query.page,
                "page_size": query.page_size,
                "total": size,
                "has_next": offset + query.page_size < size,
            }

    def get(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, event_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            self._require_visible(db, info, token, ledger_id)
            events = _history(ledger_id)
            row = db.execute(
                select(events).where(events.c.id == event_id)
            ).one_or_none()
            if row is None:
                raise DomainError("RESOURCE_NOT_FOUND")
            return _detail(db, row)
