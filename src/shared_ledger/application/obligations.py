"""Project ledger obligations under a shared or exclusive ledger guard."""

from collections import Counter, defaultdict
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from shared_ledger.domain.settlements import ACTIVE_STATUSES, compute_balances
from shared_ledger.storage.models import (
    Membership,
    MembershipEpisode,
    Record,
    Settlement,
    SettlementRequest,
    SplitAllocation,
    User,
)

from .effective_records import effective_records


def effective_admins(db: Session, ledger_id: UUID) -> set[UUID]:
    return set(
        db.scalars(
            select(Membership.user_id)
            .join(User, User.id == Membership.user_id)
            .join(MembershipEpisode, MembershipEpisode.membership_id == Membership.id)
            .where(
                Membership.ledger_id == ledger_id,
                Membership.state == "ACTIVE",
                Membership.role == "ADMIN",
                MembershipEpisode.exited_at.is_(None),
                User.status == "ENABLED",
            )
        )
    )


def check_obligations(
    db: Session, ledger_id: UUID, *, user_id: UUID | None = None
) -> Counter[str]:
    """Check whole-ledger or member-specific blockers without netting different debts."""
    blockers: Counter[str] = Counter()
    pending = select(Record.confirmation_status).where(
        Record.ledger_id == ledger_id, Record.status == "PENDING_REVIEW"
    )
    if user_id is not None:
        allocated = (
            select(SplitAllocation.user_id)
            .where(
                SplitAllocation.record_id == Record.id,
                SplitAllocation.content_version == Record.content_version,
                SplitAllocation.user_id == user_id,
            )
            .exists()
        )
        pending = pending.where(
            or_(
                Record.submitted_by_user_id == user_id,
                Record.payer_user_id == user_id,
                allocated,
            )
        )
    for confirmation in db.scalars(pending):
        blockers["PENDING_REVIEW"] += 1
        if confirmation == "REQUIRED":
            blockers["PENDING_CONTENT_CONFIRMATION"] += 1

    payments: dict[UUID, list[tuple[UUID, UUID, int]]] = defaultdict(list)
    settlements = db.execute(
        select(
            Settlement.root_record_id,
            Settlement.status,
            Settlement.payer_user_id,
            Settlement.payee_user_id,
            Settlement.amount_cents,
        ).where(
            Settlement.ledger_id == ledger_id,
            Settlement.status.in_((*ACTIVE_STATUSES, "COMPLETED")),
        )
    )
    for root_id, status, payer, payee, amount in settlements:
        if status == "COMPLETED":
            payments[root_id].append((payer, payee, amount))
        elif user_id is None or user_id in (payer, payee):
            blockers["ACTIVE_SETTLEMENT"] += 1

    for source in effective_records(
        db, ledger_id, entry_type="EXPENSE", include_allocations=True
    ):
        payer = source.root.payer_user_id
        if (
            payer is None
            or payer not in source.allocations
            or sum(source.allocations.values()) != source.effective_cents
        ):
            # An incomplete allocation cannot prove that any member is uninvolved.
            blockers["UNALLOCATED_SHARE"] += 1
            continue
        if user_id is not None and user_id not in source.allocations:
            continue
        balances = compute_balances(payer, source.allocations, payments[source.root.id])
        for participant, balance in balances.items():
            if balance.balance_cents and (
                user_id is None or user_id in (payer, participant)
            ):
                blockers["UNSETTLED_SOURCE_BALANCE"] += 1

    admins = effective_admins(db, ledger_id)
    requests = (
        select(SettlementRequest.id)
        .join(Settlement, Settlement.id == SettlementRequest.settlement_id)
        .where(
            Settlement.ledger_id == ledger_id,
            SettlementRequest.status == "PENDING",
            or_(
                and_(
                    SettlementRequest.kind == "CANCEL_SETTLEMENT",
                    SettlementRequest.initiator_user_id.in_(admins),
                    Settlement.status == "PENDING_PAYMENT",
                ),
                and_(
                    SettlementRequest.kind == "REVOKE_PAYMENT_MARK",
                    Settlement.status == "PENDING_RECEIPT",
                    SettlementRequest.target_payment_round
                    == Settlement.payment_mark_round,
                ),
            ),
        )
    )
    if user_id is not None:
        requests = requests.where(SettlementRequest.decider_user_id == user_id)
    blockers["PENDING_SETTLEMENT_REQUEST"] = len(db.scalars(requests).all())
    if user_id is not None and not admins.difference({user_id}):
        blockers["LAST_EFFECTIVE_ADMIN"] = 1
    return blockers
