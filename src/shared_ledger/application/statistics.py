"""Ledger statistics computed from approved sources and their corrections."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from shared_ledger.domain.categories import CATEGORY_LABELS
from shared_ledger.domain.errors import invalid
from shared_ledger.domain.money import format_amount
from shared_ledger.storage.models import User

from .access import load_context
from .common import Payload, RequestInfo, now_utc, timestamp
from .effective_records import EffectiveRecord, effective_records
from .identity import authorized

BUSINESS_ZONE = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class StatisticsPeriod:
    start_at: datetime
    end_at: datetime

    def __post_init__(self) -> None:
        if self.start_at.utcoffset() is None:
            raise invalid("start_at")
        if self.end_at.utcoffset() is None or self.end_at <= self.start_at:
            raise invalid("end_at")

    def metadata(self) -> Payload:
        return {
            "start_at": timestamp(self.start_at),
            "end_at": timestamp(self.end_at),
            "timezone": BUSINESS_ZONE.key,
        }


@dataclass(slots=True)
class Totals:
    income: int = 0
    expense: int = 0
    sources: int = 0
    corrections: int = 0

    def add(self, record: EffectiveRecord) -> None:
        if record.root.entry_type == "INCOME":
            self.income += record.effective_cents
        else:
            self.expense += record.effective_cents
        self.sources += 1
        self.corrections += record.correction_count

    def amounts(self) -> Payload:
        return {
            "income_amount": format_amount(self.income),
            "expense_amount": format_amount(self.expense),
            "net_amount": format_amount(self.income - self.expense),
        }


@dataclass(slots=True)
class MemberTotals:
    advanced: int = 0
    shared: int = 0
    income: int = 0
    sources: int = 0


def _page(items: list[Payload], page: int, page_size: int, total: int) -> Payload:
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "has_next": page * page_size < total,
    }


def _sorted_page(
    values: list, sort: str, keys: dict, page: int, page_size: int
) -> list:
    parts = sort.split(",")
    fields = [part.removeprefix("-") for part in parts]
    if len(fields) != len(set(fields)) or not set(fields) <= keys.keys():
        raise invalid("sort")
    # The initial sort order of values supplies the stable ID/code tie-breaker.
    for part, field in reversed(list(zip(parts, fields, strict=True))):
        values.sort(key=keys[field], reverse=part.startswith("-"))
    offset = (page - 1) * page_size
    return values[offset : offset + page_size]


def _bucket_bounds(moment: datetime, bucket: str) -> tuple[datetime, datetime | None]:
    start = moment.astimezone(BUSINESS_ZONE).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    try:
        if bucket == "DAY":
            return start, start + timedelta(days=1)
        start = start.replace(day=1)
        if start.month == 12:
            return start, start.replace(year=start.year + 1, month=1)
        return start, start.replace(month=start.month + 1)
    except (OverflowError, ValueError):
        return start, None


class StatisticsService:
    def __init__(self, sessions: sessionmaker) -> None:
        self._sessions = sessions

    @staticmethod
    def _records(
        db: Session,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        period: StatisticsPeriod,
        *,
        entry_type: str | None = None,
        include_allocations: bool = False,
    ) -> list[EffectiveRecord]:
        user = authorized(db, info, token)
        load_context(db, user.id, ledger_id).require_member()
        return effective_records(
            db,
            ledger_id,
            start_at=period.start_at,
            end_at=period.end_at,
            entry_type=entry_type,
            include_allocations=include_allocations,
        )

    def summary(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        period: StatisticsPeriod,
    ) -> Payload:
        with self._sessions.begin() as db:
            totals = Totals()
            for record in self._records(db, info, token, ledger_id, period):
                totals.add(record)
            return {
                **period.metadata(),
                **totals.amounts(),
                "approved_source_count": totals.sources,
                "approved_correction_count": totals.corrections,
                "calculated_at": timestamp(now_utc()),
            }

    def categories(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        period: StatisticsPeriod,
        *,
        page: int,
        page_size: int,
        entry_type: str | None,
        sort: str,
    ) -> Payload:
        with self._sessions.begin() as db:
            totals: dict[tuple[str, str], Totals] = defaultdict(Totals)
            for record in self._records(
                db, info, token, ledger_id, period, entry_type=entry_type
            ):
                totals[record.root.entry_type, record.root.category_code].add(record)
            selected = _sorted_page(
                sorted(totals.items(), key=lambda item: item[0][1]),
                sort,
                {
                    "category_code": lambda item: item[0][1],
                    "amount": lambda item: item[1].income + item[1].expense,
                },
                page,
                page_size,
            )
            return _page(
                [
                    {
                        "entry_type": kind,
                        "category_code": code,
                        "category_label": CATEGORY_LABELS[kind][code],
                        "amount": format_amount(value.income + value.expense),
                        "source_count": value.sources,
                    }
                    for (kind, code), value in selected
                ],
                page,
                page_size,
                len(totals),
            )

    def members(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        period: StatisticsPeriod,
        *,
        page: int,
        page_size: int,
        user_id: UUID | None,
        sort: str,
    ) -> Payload:
        with self._sessions.begin() as db:
            totals: dict[UUID, MemberTotals] = defaultdict(MemberTotals)
            for record in self._records(
                db, info, token, ledger_id, period, include_allocations=True
            ):
                if record.root.entry_type == "INCOME":
                    submitter = record.root.submitted_by_user_id
                    totals[submitter].income += record.effective_cents
                    totals[submitter].sources += 1
                    continue
                involved = set(record.allocations)
                payer = record.root.payer_user_id
                if payer is not None:
                    totals[payer].advanced += record.effective_cents
                    involved.add(payer)
                for participant, amount in record.allocations.items():
                    totals[participant].shared += amount
                for participant in involved:
                    totals[participant].sources += 1

            if user_id is not None:
                totals = {user_id: totals[user_id]} if user_id in totals else {}
            selected = _sorted_page(
                sorted(totals.items()),
                sort,
                {
                    "user_id": lambda item: item[0],
                    "advanced_expense_amount": lambda item: item[1].advanced,
                    "shared_expense_amount": lambda item: item[1].shared,
                },
                page,
                page_size,
            )
            nicknames = {
                key: nickname
                for key, nickname in db.execute(
                    select(User.id, User.nickname).where(
                        User.id.in_([key for key, _ in selected])
                    )
                )
            }
            return _page(
                [
                    {
                        "user_id": str(participant),
                        "nickname": nicknames.get(participant),
                        "advanced_expense_amount": format_amount(value.advanced),
                        "shared_expense_amount": format_amount(value.shared),
                        "income_amount": format_amount(value.income),
                        "source_count": value.sources,
                    }
                    for participant, value in selected
                ],
                page,
                page_size,
                len(totals),
            )

    def time_series(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        period: StatisticsPeriod,
        *,
        page: int,
        page_size: int,
        bucket: str,
        sort: str,
    ) -> Payload:
        with self._sessions.begin() as db:
            buckets: dict[datetime, Totals] = defaultdict(Totals)
            ends: dict[datetime, datetime | None] = {}
            for record in self._records(db, info, token, ledger_id, period):
                start, end = _bucket_bounds(record.root.occurred_at, bucket)
                buckets[start].add(record)
                ends[start] = end
            offset = (page - 1) * page_size
            selected = sorted(buckets, reverse=sort == "-start_at")[
                offset : offset + page_size
            ]
            return _page(
                [
                    {
                        "period": start.strftime(
                            "%Y-%m-%d" if bucket == "DAY" else "%Y-%m"
                        ),
                        "start_at": timestamp(max(start, period.start_at)),
                        "end_at": timestamp(
                            min(ends[start] or period.end_at, period.end_at)
                        ),
                        **buckets[start].amounts(),
                        "source_count": buckets[start].sources,
                    }
                    for start in selected
                ],
                page,
                page_size,
                len(buckets),
            )
