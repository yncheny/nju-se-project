"""Member-scoped ledger access shared by ledger use cases."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, aliased

from shared_ledger.domain.errors import DomainError
from shared_ledger.storage.models import Ledger, Membership, MembershipEpisode, User

from .common import RequestInfo
from .identity import authorized


@dataclass(frozen=True, slots=True)
class LedgerContext:
    ledger: Ledger
    membership: Membership
    episode_id: UUID
    active_member_count: int

    def require_member(self) -> None:
        if self.membership.state != "ACTIVE":
            raise DomainError("RESOURCE_NOT_FOUND")

    def require_admin(self) -> None:
        self.require_member()
        if self.membership.role != "ADMIN":
            raise DomainError("FORBIDDEN")

    def require_open(self) -> None:
        if self.ledger.status != "OPEN":
            raise DomainError("LEDGER_CLOSED")


def visible_ledgers(user_id: UUID) -> Select:
    """Rows for ledgers where the user currently has read access."""
    return (
        select(
            Ledger.id.label("ledger_id"),
            Membership.id.label("membership_id"),
            MembershipEpisode.id.label("episode_id"),
        )
        .select_from(Ledger)
        .join(Membership, Membership.ledger_id == Ledger.id)
        .join(MembershipEpisode, MembershipEpisode.membership_id == Membership.id)
        .where(
            Membership.user_id == user_id,
            Membership.state == "ACTIVE",
            MembershipEpisode.exited_at.is_(None),
        )
    )


def active_member_count():
    other = aliased(Membership)
    return (
        select(func.count())
        .where(other.ledger_id == Ledger.id, other.state == "ACTIVE")
        .correlate(Ledger)
        .scalar_subquery()
    )


def load_context(db: Session, user_id: UUID, ledger_id: UUID) -> LedgerContext:
    visible = visible_ledgers(user_id).where(Ledger.id == ledger_id).subquery()
    row = db.execute(
        select(Ledger, Membership, visible.c.episode_id, active_member_count())
        .select_from(visible)
        .join(Ledger, Ledger.id == visible.c.ledger_id)
        .join(Membership, Membership.id == visible.c.membership_id)
    ).one_or_none()
    if row is None:
        raise DomainError("RESOURCE_NOT_FOUND")
    return LedgerContext(*row)


def lock_ledger(db: Session, ledger_id: UUID, *, read: bool = False) -> str:
    """Acquire the financial transaction guard before locking ledger child rows."""
    status = db.scalar(
        select(Ledger.status)
        .where(Ledger.id == ledger_id)
        .with_for_update(read=read, key_share=not read)
    )
    if status is None:
        raise DomainError("RESOURCE_NOT_FOUND")
    return status


def load_guarded_context(
    db: Session, user_id: UUID, ledger_id: UUID, *, read: bool
) -> LedgerContext:
    # Never give a hidden ledger's lock to a non-member. Refresh facts after waiting.
    visible = visible_ledgers(user_id).subquery()
    if (
        db.scalar(select(visible.c.ledger_id).where(visible.c.ledger_id == ledger_id))
        is None
    ):
        raise DomainError("RESOURCE_NOT_FOUND")
    lock_ledger(db, ledger_id, read=read)
    return load_context(db, user_id, ledger_id)


def authorize_ledger_write(
    db: Session, info: RequestInfo, token: str | None, ledger_id: UUID, epoch: str
) -> tuple[User, LedgerContext]:
    user = authorized(db, info, token, epoch)
    return user, load_guarded_context(db, user.id, ledger_id, read=False)
