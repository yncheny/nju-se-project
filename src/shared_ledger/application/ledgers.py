"""Member-scoped ledger creation and queries."""

from dataclasses import asdict, dataclass
from uuid import UUID, uuid4

from sqlalchemy import func, select, true
from sqlalchemy.orm import sessionmaker

from shared_ledger.domain.errors import DomainError, invalid
from shared_ledger.storage.models import (
    Ledger,
    Membership,
    MembershipEpisode,
)

from .access import active_member_count, load_context, visible_ledgers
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
from .event_writes import append_ledger_event
from .identity import authenticate


@dataclass(frozen=True, slots=True)
class NewLedger:
    name: str
    description: str | None


@dataclass(frozen=True, slots=True)
class LedgerQuery:
    page: int = 1
    page_size: int = 20
    q: str | None = None
    status: str | None = None
    sort: str = "-created_at,-id"

    def order_by(self) -> tuple:
        allowed = {
            "created_at": Ledger.created_at,
            "name": Ledger.name,
            "id": Ledger.id,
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
            order.append(Ledger.id.desc())
        return tuple(order)


def _summary(
    ledger: Ledger, membership: Membership, episode_id: UUID, count: int
) -> Payload:
    return {
        "id": str(ledger.id),
        "name": ledger.name,
        "status": ledger.status,
        "version": ledger.version,
        "created_at": timestamp(ledger.created_at),
        "closed_at": timestamp(ledger.closed_at),
        "my_membership": {
            "id": str(membership.id),
            "role": membership.role,
            "version": membership.version,
            "episode_id": str(episode_id),
        },
        "active_member_count": count,
    }


def _detail(
    ledger: Ledger, membership: Membership, episode_id: UUID, count: int
) -> Payload:
    return {
        **_summary(ledger, membership, episode_id, count),
        "description": ledger.description,
        "created_by_user_id": str(ledger.created_by_user_id),
        "updated_at": timestamp(ledger.updated_at),
        "currency": "CNY",
        "business_timezone": "Asia/Shanghai",
        "storage_mode": "CLOUD_SHARED",
    }


def _get_visible(db, user_id: UUID, ledger_id: UUID) -> Payload:
    context = load_context(db, user_id, ledger_id)
    return _detail(
        context.ledger,
        context.membership,
        context.episode_id,
        context.active_member_count,
    )


class LedgerService:
    def __init__(self, sessions: sessionmaker) -> None:
        self._sessions = sessions

    def create(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        key: UUID,
        command: NewLedger,
    ) -> tuple[Payload, bool]:
        with self._sessions.begin() as db:
            instance = control(db, info)
            require_normal(instance)
            user, _ = authenticate(db, instance, token)
            if expected_epoch != str(instance.business_epoch):
                raise DomainError("BUSINESS_EPOCH_MISMATCH")
            creation = Creation(
                "create_ledger", str(user.id), key, fingerprint(asdict(command))
            )
            prior = creation.find(db)
            if prior is not None:
                _get_visible(db, user.id, UUID(prior["id"]))
                return prior, True

            now = now_utc()
            ledger = Ledger(
                id=uuid4(),
                name=command.name,
                description=command.description,
                status="OPEN",
                version=1,
                created_by_user_id=user.id,
                created_at=now,
                updated_at=now,
            )
            db.add(ledger)
            db.flush()
            membership = Membership(
                id=uuid4(),
                ledger_id=ledger.id,
                user_id=user.id,
                role="ADMIN",
                state="ACTIVE",
                version=1,
                created_at=now,
            )
            db.add(membership)
            db.flush()
            episode = MembershipEpisode(
                id=uuid4(), membership_id=membership.id, joined_at=now
            )
            db.add(episode)
            append_ledger_event(
                db, ledger, user.id, "LEDGER_CREATED", now, {"after": "OPEN"}
            )
            append_ledger_event(
                db,
                ledger,
                user.id,
                "MEMBER_JOINED",
                now,
                {
                    "membership_id": str(membership.id),
                    "episode_id": str(episode.id),
                    "user_id": str(user.id),
                    "after": "ACTIVE",
                    "role": "ADMIN",
                    "membership_version": membership.version,
                },
            )
            result = _detail(ledger, membership, episode.id, 1)
            creation.complete(db, result)
            return result, False

    def get(self, info: RequestInfo, token: str | None, ledger_id: UUID) -> Payload:
        with self._sessions.begin() as db:
            instance = control(db, info)
            require_normal(instance)
            user, _ = authenticate(db, instance, token)
            return _get_visible(db, user.id, ledger_id)

    def list(self, info: RequestInfo, token: str | None, query: LedgerQuery) -> Payload:
        with self._sessions.begin() as db:
            instance = control(db, info)
            require_normal(instance)
            user, _ = authenticate(db, instance, token)
            selected = visible_ledgers(user.id)
            if query.status is not None:
                selected = selected.where(Ledger.status == query.status)
            if query.q is not None:
                selected = selected.where(
                    Ledger.name.icontains(query.q, autoescape=True)
                )
            visible = selected.cte("visible_ledgers")
            order = query.order_by()
            offset = (query.page - 1) * query.page_size
            page = (
                select(visible)
                .join(Ledger, Ledger.id == visible.c.ledger_id)
                .order_by(*order)
                .offset(offset)
                .limit(query.page_size)
                .subquery()
            )
            total = select(func.count().label("size")).select_from(visible).subquery()
            rows = db.execute(
                select(
                    Ledger,
                    Membership,
                    page.c.episode_id,
                    active_member_count(),
                    total.c.size,
                )
                .select_from(total)
                .outerjoin(page, true())
                .outerjoin(Ledger, Ledger.id == page.c.ledger_id)
                .outerjoin(Membership, Membership.id == page.c.membership_id)
                .order_by(*order)
            ).all()
            size = rows[0].size
            return {
                "items": [
                    _summary(ledger, membership, episode, count)
                    for ledger, membership, episode, count, _ in rows
                    if ledger is not None
                ],
                "page": query.page,
                "page_size": query.page_size,
                "total": size,
                "has_next": offset + query.page_size < size,
            }
