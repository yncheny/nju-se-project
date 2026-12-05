"""Effective source amounts and current allocations from one database statement."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session, aliased

from shared_ledger.storage.models import Record, SplitAllocation


@dataclass(frozen=True, slots=True)
class EffectiveRecord:
    root: Record
    effective_cents: int
    correction_count: int
    allocations: dict[UUID, int]


def effective_records(
    db: Session,
    ledger_id: UUID,
    *,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    entry_type: str | None = None,
    include_allocations: bool = False,
) -> list[EffectiveRecord]:
    roots_query = select(Record).where(
        Record.ledger_id == ledger_id,
        Record.kind == "ORDINARY",
        Record.status == "APPROVED",
    )
    if start_at is not None:
        roots_query = roots_query.where(Record.occurred_at >= start_at)
    if end_at is not None:
        roots_query = roots_query.where(Record.occurred_at < end_at)
    if entry_type is not None:
        roots_query = roots_query.where(Record.entry_type == entry_type)
    roots = roots_query.cte("effective_roots")
    root = aliased(Record, roots)
    by_source = {"partition_by": Record.root_record_id}
    adjustments = (
        select(
            Record.root_record_id,
            Record.id,
            Record.content_version,
            func.sum(Record.amount_cents).over(**by_source).label("delta"),
            func.count().over(**by_source).label("correction_count"),
            func.row_number()
            .over(**by_source, order_by=Record.basis_adjustment_version.desc())
            .label("latest"),
        )
        .join(roots, roots.c.id == Record.root_record_id)
        .where(
            Record.ledger_id == ledger_id,
            Record.kind == "CORRECTION",
            Record.status == "APPROVED",
        )
        .subquery()
    )
    statement = select(
        root,
        root.amount_cents + func.coalesce(adjustments.c.delta, 0),
        func.coalesce(adjustments.c.correction_count, 0),
    ).outerjoin(
        adjustments,
        and_(adjustments.c.root_record_id == root.id, adjustments.c.latest == 1),
    )
    if include_allocations:
        statement = statement.add_columns(
            SplitAllocation.user_id, SplitAllocation.amount_cents
        ).outerjoin(
            SplitAllocation,
            and_(
                SplitAllocation.record_id == func.coalesce(adjustments.c.id, root.id),
                SplitAllocation.content_version
                == func.coalesce(adjustments.c.content_version, root.content_version),
            ),
        )

    records: dict[UUID, EffectiveRecord] = {}
    for source, total, count, *allocation in db.execute(statement):
        if source.id not in records:
            records[source.id] = EffectiveRecord(source, int(total), count, {})
        if allocation and allocation[0] is not None:
            records[source.id].allocations[allocation[0]] = allocation[1]
    return list(records.values())
