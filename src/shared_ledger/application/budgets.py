"""Budgets, usage thresholds and the effective-record projection."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from shared_ledger.domain.categories import CATEGORY_LABELS
from shared_ledger.domain.errors import DomainError, invalid
from shared_ledger.domain.money import format_amount, parse_amount
from shared_ledger.storage.models import (
    Budget,
    BudgetThresholdEvent,
    Ledger,
)

from .access import authorize_ledger_write, load_guarded_context, lock_ledger
from .common import (
    Creation,
    Payload,
    RequestInfo,
    control,
    fingerprint,
    now_utc,
    require_normal,
    timestamp,
)
from .effective_records import EffectiveRecord, effective_records
from .event_writes import append_ledger_event
from .identity import authorized


@dataclass(frozen=True, slots=True)
class BudgetCommand:
    category_code: str | None
    period_start: datetime
    period_end: datetime
    limit: str


@dataclass(frozen=True, slots=True)
class BudgetQuery:
    page: int = 1
    page_size: int = 20
    enabled: bool | None = None
    scope: str | None = None
    category_code: str | None = None
    period_phase: str | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None
    sort: str = "-start_at,-id"


def _expenses(db: Session, budgets: list[Budget]) -> list[EffectiveRecord]:
    if not budgets:
        return []
    return effective_records(
        db,
        budgets[0].ledger_id,
        start_at=min(budget.period_start for budget in budgets),
        end_at=max(budget.period_end for budget in budgets),
        entry_type="EXPENSE",
    )


def budget_usage(budget: Budget, records: list[EffectiveRecord]) -> int:
    return sum(
        record.effective_cents
        for record in records
        if budget.period_start <= record.root.occurred_at < budget.period_end
        and (
            budget.category_code is None
            or record.root.category_code == budget.category_code
        )
    )


def _thresholds(usage_cents: int, limit_cents: int) -> list[str]:
    thresholds = []
    if usage_cents * 100 >= limit_cents * 80:
        thresholds.append("80")
    if usage_cents > limit_cents:
        thresholds.append("OVER")
    return thresholds


def evaluate_ledger_budgets(db: Session, ledger_id: UUID) -> None:
    """Evaluate under the same guard as budget edits and effective expense writes."""
    if lock_ledger(db, ledger_id) != "OPEN":
        return
    moment = now_utc()
    budgets = db.scalars(
        select(Budget).where(
            Budget.ledger_id == ledger_id,
            Budget.enabled.is_(True),
            Budget.period_start <= moment,
            Budget.period_end > moment,
        )
    ).all()
    records = _expenses(db, budgets)
    for budget in budgets:
        usage = budget_usage(budget, records)
        for threshold in _thresholds(usage, budget.limit_cents):
            db.execute(
                insert(BudgetThresholdEvent)
                .values(
                    id=uuid4(),
                    budget_id=budget.id,
                    threshold=threshold,
                    usage_cents=usage,
                    limit_cents=budget.limit_cents,
                    triggered_at=moment,
                    budget_version=budget.version,
                    request_id=db.info.get("request_id"),
                )
                .on_conflict_do_nothing(index_elements=["budget_id", "threshold"])
            )


def _budget_payload(
    budget: Budget, records: list[EffectiveRecord], moment: datetime
) -> Payload:
    usage = budget_usage(budget, records)
    thresholds = _thresholds(usage, budget.limit_cents)
    percent = round(Fraction(usage * 10_000, budget.limit_cents))
    remaining = budget.limit_cents - usage
    return {
        "id": str(budget.id),
        "ledger_id": str(budget.ledger_id),
        "category_code": budget.category_code,
        "start_at": timestamp(budget.period_start),
        "end_at": timestamp(budget.period_end),
        "limit_amount": format_amount(budget.limit_cents),
        "period_phase": (
            "NOT_STARTED"
            if moment < budget.period_start
            else "CURRENT"
            if moment < budget.period_end
            else "ENDED"
        ),
        "usage": {
            "used_amount": format_amount(usage),
            "remaining_amount": format_amount(remaining),
            "over_amount": format_amount(max(-remaining, 0)),
            "usage_percent": f"{percent // 100}.{percent % 100:02d}",
            "level": "EXCEEDED"
            if "OVER" in thresholds
            else "WARNING"
            if thresholds
            else "NORMAL",
            "calculated_at": timestamp(moment),
        },
        "version": budget.version,
        "enabled": budget.enabled,
        "created_at": timestamp(budget.created_at),
        "created_by_user_id": str(budget.created_by_user_id),
        "updated_at": timestamp(budget.updated_at),
        "disabled_at": None if budget.enabled else timestamp(budget.updated_at),
    }


def _single_budget_payload(db: Session, budget: Budget) -> Payload:
    return _budget_payload(budget, _expenses(db, [budget]), now_utc())


def _authorize_budget_read(
    db: Session, info: RequestInfo, token: str | None, ledger_id: UUID
) -> None:
    user = authorized(db, info, token)
    load_guarded_context(db, user.id, ledger_id, read=True).require_member()


def _validate_command(command: BudgetCommand) -> tuple[int, datetime, datetime]:
    if (
        command.period_start.utcoffset() is None
        or command.period_end.utcoffset() is None
    ):
        raise invalid("start_at")
    if command.period_start >= command.period_end:
        raise invalid("end_at")
    if (
        command.category_code is not None
        and command.category_code not in CATEGORY_LABELS["EXPENSE"]
    ):
        raise invalid("category_code")
    return (
        parse_amount(command.limit, field="limit_amount"),
        command.period_start,
        command.period_end,
    )


class BudgetService:
    def __init__(self, sessions: sessionmaker) -> None:
        self._sessions = sessions

    def evaluate_current(self) -> None:
        """Restricted job entry point; selects candidates, then rechecks per ledger."""
        with self._sessions.begin() as db:
            require_normal(control(db, RequestInfo(), track_request=False))
            moment = now_utc()
            ledger_ids = db.scalars(
                select(Budget.ledger_id)
                .join(Ledger, Ledger.id == Budget.ledger_id)
                .where(
                    Ledger.status == "OPEN",
                    Budget.enabled.is_(True),
                    Budget.period_start <= moment,
                    Budget.period_end > moment,
                )
                .distinct()
            ).all()
        for ledger_id in ledger_ids:
            with self._sessions.begin() as db:
                require_normal(control(db, RequestInfo(), track_request=False))
                evaluate_ledger_budgets(db, ledger_id)

    def create(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        key: UUID,
        command: BudgetCommand,
    ) -> tuple[Payload, bool]:
        limit, start, end = _validate_command(command)
        with self._sessions.begin() as db:
            user, context = authorize_ledger_write(db, info, token, ledger_id, epoch)
            context.require_admin()
            creation = Creation(
                "create_budget",
                f"{ledger_id}:{user.id}",
                key,
                fingerprint(
                    {
                        "category_code": command.category_code,
                        "period_start": start.isoformat(),
                        "period_end": end.isoformat(),
                        "limit_cents": limit,
                    }
                ),
            )
            prior = creation.find(db)
            if prior is not None:
                return prior, True
            context.require_open()
            overlapping = db.scalar(
                select(func.count())
                .select_from(Budget)
                .where(
                    Budget.ledger_id == ledger_id,
                    Budget.enabled.is_(True),
                    Budget.category_code.is_not_distinct_from(command.category_code),
                    Budget.period_start < end,
                    Budget.period_end > start,
                )
            )
            if overlapping:
                raise DomainError("BUDGET_PERIOD_OVERLAP")
            now = now_utc()
            budget = Budget(
                id=uuid4(),
                ledger_id=ledger_id,
                category_code=command.category_code,
                period_start=start,
                period_end=end,
                limit_cents=limit,
                version=1,
                enabled=True,
                created_by_user_id=user.id,
                created_at=now,
                updated_at=now,
            )
            db.add(budget)
            db.flush()
            append_ledger_event(
                db,
                context.ledger,
                user.id,
                "BUDGET_CREATED",
                now,
                {
                    "budget_id": str(budget.id),
                    "budget_version": budget.version,
                    "after": "ENABLED",
                    "changes": {
                        "limit_amount": {"before": None, "after": format_amount(limit)},
                        "category_code": {
                            "before": None,
                            "after": budget.category_code,
                        },
                        "start_at": {"before": None, "after": timestamp(start)},
                        "end_at": {"before": None, "after": timestamp(end)},
                    },
                },
            )
            evaluate_ledger_budgets(db, ledger_id)
            payload = _single_budget_payload(db, budget)
            creation.complete(db, payload)
            return payload, False

    def list(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        query: BudgetQuery,
    ) -> Payload:
        with self._sessions.begin() as db:
            _authorize_budget_read(db, info, token, ledger_id)
            moment = now_utc()
            filters = [Budget.ledger_id == ledger_id]
            if query.enabled is not None:
                filters.append(Budget.enabled.is_(query.enabled))
            if query.scope == "LEDGER":
                if query.category_code is not None:
                    raise invalid("category_code")
                filters.append(Budget.category_code.is_(None))
            elif query.scope == "CATEGORY":
                filters.append(Budget.category_code.is_not(None))
            if query.category_code is not None:
                if query.category_code not in CATEGORY_LABELS["EXPENSE"]:
                    raise invalid("category_code")
                filters.append(Budget.category_code == query.category_code)
            if (query.start_at is None) != (query.end_at is None):
                raise invalid("end_at" if query.end_at is None else "start_at")
            if query.start_at is not None and query.end_at is not None:
                if query.start_at >= query.end_at:
                    raise invalid("end_at")
                filters.extend(
                    (
                        Budget.period_start < query.end_at,
                        Budget.period_end > query.start_at,
                    )
                )
            if query.period_phase == "NOT_STARTED":
                filters.append(Budget.period_start > moment)
            elif query.period_phase == "CURRENT":
                filters.extend(
                    (Budget.period_start <= moment, Budget.period_end > moment)
                )
            elif query.period_phase == "ENDED":
                filters.append(Budget.period_end <= moment)
            total = db.scalar(select(func.count()).select_from(Budget).where(*filters))
            rows = db.scalars(
                select(Budget)
                .where(*filters)
                .order_by(*self._order(query.sort))
                .offset((query.page - 1) * query.page_size)
                .limit(query.page_size)
            ).all()
            records = _expenses(db, list(rows))
            return {
                "items": [_budget_payload(row, records, moment) for row in rows],
                "page": query.page,
                "page_size": query.page_size,
                "total": total,
                "has_next": (query.page - 1) * query.page_size + query.page_size
                < total,
            }

    @staticmethod
    def _order(sort: str) -> tuple:
        allowed = {
            "created_at": Budget.created_at,
            "start_at": Budget.period_start,
            "id": Budget.id,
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
            order.append(Budget.id.desc())
        return tuple(order)

    def get(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, budget_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            _authorize_budget_read(db, info, token, ledger_id)
            return _single_budget_payload(db, self._row(db, ledger_id, budget_id))

    @staticmethod
    def _row(
        db: Session, ledger_id: UUID, budget_id: UUID, *, lock: bool = False
    ) -> Budget:
        statement = select(Budget).where(
            Budget.id == budget_id, Budget.ledger_id == ledger_id
        )
        if lock:
            statement = statement.with_for_update()
        row = db.scalar(statement)
        if row is None:
            raise DomainError("RESOURCE_NOT_FOUND")
        return row

    def update_limit(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        budget_id: UUID,
        expected_version: int,
        limit: str,
    ) -> Payload:
        cents = parse_amount(limit, field="limit_amount")
        with self._sessions.begin() as db:
            user, context = authorize_ledger_write(db, info, token, ledger_id, epoch)
            context.require_admin()
            context.require_open()
            row = self._row(db, ledger_id, budget_id, lock=True)
            if not row.enabled:
                raise DomainError("BUDGET_DISABLED")
            if expected_version != row.version:
                raise DomainError("VERSION_CONFLICT", field="expected_version")
            if row.limit_cents == cents:
                return _single_budget_payload(db, row)
            before = row.limit_cents
            row.limit_cents = cents
            row.version += 1
            row.updated_at = now_utc()
            append_ledger_event(
                db,
                context.ledger,
                user.id,
                "BUDGET_LIMIT_CHANGED",
                row.updated_at,
                {
                    "budget_id": str(row.id),
                    "budget_version": row.version,
                    "before": "ENABLED",
                    "after": "ENABLED",
                    "changes": {
                        "limit_amount": {
                            "before": format_amount(before),
                            "after": format_amount(cents),
                        }
                    },
                },
            )
            evaluate_ledger_budgets(db, ledger_id)
            return _single_budget_payload(db, row)

    def disable(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        budget_id: UUID,
        expected_version: int,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = authorize_ledger_write(db, info, token, ledger_id, epoch)
            context.require_admin()
            context.require_open()
            row = self._row(db, ledger_id, budget_id, lock=True)
            if expected_version != row.version:
                raise DomainError("VERSION_CONFLICT", field="expected_version")
            if not row.enabled:
                return _single_budget_payload(db, row)
            row.enabled = False
            row.version += 1
            row.updated_at = now_utc()
            append_ledger_event(
                db,
                context.ledger,
                user.id,
                "BUDGET_DISABLED",
                row.updated_at,
                {
                    "budget_id": str(row.id),
                    "budget_version": row.version,
                    "before": "ENABLED",
                    "after": "DISABLED",
                },
            )
            return _single_budget_payload(db, row)

    def alerts(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        *,
        page: int,
        page_size: int,
        budget_id: UUID | None,
        threshold: str | None,
        sort: str,
    ) -> Payload:
        with self._sessions.begin() as db:
            _authorize_budget_read(db, info, token, ledger_id)
            filters = [Budget.ledger_id == ledger_id]
            if budget_id is not None:
                filters.append(Budget.id == budget_id)
            aggregates = (
                select(
                    BudgetThresholdEvent.budget_id,
                    func.max(BudgetThresholdEvent.triggered_at).label("last_event_at"),
                )
                .join(Budget, Budget.id == BudgetThresholdEvent.budget_id)
                .where(*filters)
                .group_by(BudgetThresholdEvent.budget_id)
            )
            if threshold is not None:
                stored = "80" if threshold == "REACHED_80" else "OVER"
                aggregates = aggregates.having(
                    func.bool_or(BudgetThresholdEvent.threshold == stored)
                )
            groups = aggregates.subquery()
            order = self._order_alerts(groups, sort)
            total = db.scalar(select(func.count()).select_from(groups)) or 0
            offset = (page - 1) * page_size
            selected = (
                select(groups)
                .order_by(*order)
                .offset(offset)
                .limit(page_size)
                .subquery()
            )
            rows = db.execute(
                select(BudgetThresholdEvent, Budget)
                .join(Budget, Budget.id == BudgetThresholdEvent.budget_id)
                .join(selected, selected.c.budget_id == Budget.id)
                .order_by(
                    *self._order_alerts(selected, sort),
                    BudgetThresholdEvent.triggered_at.desc(),
                    BudgetThresholdEvent.id.desc(),
                )
            ).all()
            budgets: dict[UUID, Budget] = {}
            events: dict[UUID, list[Payload]] = defaultdict(list)
            for event, budget in rows:
                budgets[budget.id] = budget
                events[budget.id].append(
                    {
                        "id": str(event.id),
                        "budget_id": str(budget.id),
                        "threshold": (
                            "REACHED_80" if event.threshold == "80" else "EXCEEDED_100"
                        ),
                        "usage_amount": format_amount(event.usage_cents),
                        "limit_amount": format_amount(event.limit_cents),
                        "triggered_at": timestamp(event.triggered_at),
                    }
                )
            records = _expenses(db, list(budgets.values()))
            moment = now_utc()
            return {
                "items": [
                    {
                        "budget_id": str(budget.id),
                        "ledger_id": str(budget.ledger_id),
                        "start_at": timestamp(budget.period_start),
                        "end_at": timestamp(budget.period_end),
                        "events": events[budget.id],
                        "highest_recorded_threshold": (
                            "EXCEEDED_100"
                            if any(
                                e["threshold"] == "EXCEEDED_100"
                                for e in events[budget.id]
                            )
                            else "REACHED_80"
                        ),
                        "last_event_at": events[budget.id][0]["triggered_at"],
                        "budget": _budget_payload(budget, records, moment),
                    }
                    for budget in budgets.values()
                ],
                "page": page,
                "page_size": page_size,
                "total": total,
                "has_next": offset + page_size < total,
            }

    @staticmethod
    def _order_alerts(groups, sort: str) -> tuple:
        parts = sort.split(",")
        keys = [part.removeprefix("-") for part in parts]
        if len(set(keys)) != len(keys) or not set(keys) <= {
            "last_event_at",
            "budget_id",
        }:
            raise invalid("sort")
        order = [
            groups.c[key].desc() if part.startswith("-") else groups.c[key].asc()
            for part, key in zip(parts, keys, strict=True)
        ]
        if "budget_id" not in keys:
            order.append(groups.c.budget_id.desc())
        return tuple(order)
