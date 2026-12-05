"""Invitation, acceptance and administrator confirmation workflow."""

from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from shared_ledger.domain.errors import DomainError, invalid
from shared_ledger.storage.models import (
    Invitation,
    InvitationEvent,
    Ledger,
    Membership,
    MembershipEpisode,
    User,
)

from .access import authorize_ledger_write, load_context, lock_ledger
from .common import (
    Creation,
    Payload,
    RequestInfo,
    fingerprint,
    now_utc,
    timestamp,
)
from .event_writes import append_ledger_event
from .identity import authorized

UNFINISHED = ("PENDING_ACCEPTANCE", "PENDING_CONFIRMATION")


@dataclass(frozen=True, slots=True)
class NewInvitation:
    invitee_user_id: UUID


@dataclass(frozen=True, slots=True)
class InvitationQuery:
    page: int = 1
    page_size: int = 20
    status: str | None = None
    invitee_user_id: UUID | None = None
    ledger_id: UUID | None = None
    sort: str = "-created_at,-id"

    def order_by(self) -> tuple:
        allowed = {"created_at": Invitation.created_at, "id": Invitation.id}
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
            order.append(Invitation.id.desc())
        return tuple(order)


@dataclass(frozen=True, slots=True)
class MemberQuery:
    page: int = 1
    page_size: int = 20
    state: str | None = "ACTIVE"
    role: str | None = None
    q: str | None = None
    sort: str = "created_at,id"

    def order_by(self) -> tuple:
        allowed = {"created_at": Membership.created_at, "id": Membership.id}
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
            order.append(Membership.id.asc())
        return tuple(order)


def _base(invitation: Invitation) -> Payload:
    return {
        "id": str(invitation.id),
        "ledger_id": str(invitation.ledger_id),
        "version": invitation.version,
        "status": invitation.status,
        "inviter_user_id": str(invitation.inviter_user_id),
        "invitee_user_id": str(invitation.invitee_user_id),
        "inviter_nickname_snapshot": invitation.inviter_nickname_snapshot,
        "invitee_nickname_snapshot": invitation.invitee_nickname_snapshot,
        "created_at": timestamp(invitation.created_at),
        "accepted_at": timestamp(invitation.accepted_at),
        "completed_at": timestamp(invitation.completed_at),
        "invalidated_at": timestamp(invitation.invalidated_at),
        "invalidated_reason": invitation.invalidated_reason,
        "reason": invitation.reason,
    }


def _admin(invitation: Invitation) -> Payload:
    return {
        **_base(invitation),
        "confirmed_by_user_id": (
            str(invitation.confirmed_by_user_id)
            if invitation.confirmed_by_user_id is not None
            else None
        ),
        "joined_membership_id": (
            str(invitation.joined_membership_id)
            if invitation.joined_membership_id is not None
            else None
        ),
        "joined_episode_id": (
            str(invitation.joined_episode_id)
            if invitation.joined_episode_id is not None
            else None
        ),
    }


def _join_receipt(invitation: Invitation) -> Payload | None:
    if invitation.status != "COMPLETED":
        return None
    return {
        "invitation_id": str(invitation.id),
        "ledger_id": str(invitation.ledger_id),
        "membership_id": str(invitation.joined_membership_id),
        "episode_id": str(invitation.joined_episode_id),
        "joined_at": timestamp(invitation.joined_at),
        "initial_role": "MEMBER",
    }


def _received(invitation: Invitation) -> Payload:
    return {
        **_base(invitation),
        "ledger_name_snapshot": invitation.ledger_name_snapshot,
        "join_receipt": _join_receipt(invitation),
    }


def _completion(invitation: Invitation, *, already_completed: bool) -> Payload:
    return {
        "invitation": _admin(invitation),
        "join_receipt": _join_receipt(invitation),
        "already_completed": already_completed,
    }


def _event(
    db: Session,
    invitation: Invitation,
    kind: str,
    actor_user_id: UUID,
    reason: str | None = None,
) -> None:
    db.add(
        InvitationEvent(
            id=uuid4(),
            invitation_id=invitation.id,
            kind=kind,
            actor_user_id=actor_user_id,
            version=invitation.version,
            reason=reason,
            created_at=now_utc(),
            request_id=db.info.get("request_id"),
        )
    )


def invalidate_open_invitations(
    db: Session, ledger_id: UUID, actor_id: UUID, closed_at
) -> None:
    """Caller holds the ledger write guard."""
    invitations = db.scalars(
        select(Invitation).where(
            Invitation.ledger_id == ledger_id, Invitation.status.in_(UNFINISHED)
        )
    ).all()
    for invitation in invitations:
        invitation.status = "INVALIDATED"
        invitation.invalidated_at = closed_at
        invitation.invalidated_reason = "LEDGER_CLOSED"
        invitation.version += 1
        _event(db, invitation, "INVALIDATED", actor_id, "LEDGER_CLOSED")


def _page(items: list[Payload], query, total: int) -> Payload:
    return {
        "items": items,
        "page": query.page,
        "page_size": query.page_size,
        "total": total,
        "has_next": (query.page - 1) * query.page_size + query.page_size < total,
    }


def _lock_invitation(db: Session, invitation_id: UUID) -> Invitation:
    invitation = db.scalar(
        select(Invitation).where(Invitation.id == invitation_id).with_for_update()
    )
    if invitation is None:
        raise DomainError("RESOURCE_NOT_FOUND")
    return invitation


def _require_open_ledger(db: Session, ledger_id: UUID) -> Ledger:
    ledger = db.get(Ledger, ledger_id)
    if ledger is None:
        raise DomainError("RESOURCE_NOT_FOUND")
    if ledger.status != "OPEN":
        raise DomainError("LEDGER_CLOSED")
    return ledger


def _required_reason(reason: str | None) -> str:
    if reason is None or not reason.strip() or len(reason) > 500:
        raise invalid("reason")
    return reason


def _member_dto(
    membership: Membership,
    nickname: str,
    account_status: str,
    episode_id: UUID | None,
    joined_at,
    exited_at,
) -> Payload:
    return {
        "id": str(membership.id),
        "ledger_id": str(membership.ledger_id),
        "user_id": str(membership.user_id),
        "nickname": nickname,
        "avatar": None,
        "state": membership.state,
        "role": membership.role,
        "version": membership.version,
        "episode_id": str(episode_id) if episode_id is not None else None,
        "created_at": timestamp(membership.created_at),
        "joined_at": timestamp(joined_at),
        "exited_at": timestamp(exited_at),
        "is_effective_admin": (
            membership.state == "ACTIVE"
            and membership.role == "ADMIN"
            and account_status == "ENABLED"
        ),
    }


def _episode_column():
    return (
        select(MembershipEpisode.id)
        .where(MembershipEpisode.membership_id == Membership.id)
        .order_by(MembershipEpisode.joined_at.desc())
        .limit(1)
        .correlate(Membership)
        .scalar_subquery()
    )


def _joined_column():
    return (
        select(func.max(MembershipEpisode.joined_at))
        .where(MembershipEpisode.membership_id == Membership.id)
        .correlate(Membership)
        .scalar_subquery()
    )


def _exited_column():
    return (
        select(func.max(MembershipEpisode.exited_at))
        .where(MembershipEpisode.membership_id == Membership.id)
        .correlate(Membership)
        .scalar_subquery()
    )


def _member_rows(db: Session, ledger_id: UUID, query: MemberQuery):
    filters = [Membership.ledger_id == ledger_id]
    if query.state is not None:
        filters.append(Membership.state == query.state)
    if query.role is not None:
        filters.append(Membership.role == query.role)
    if query.q is not None:
        filters.append(User.nickname.icontains(query.q, autoescape=True))
    base = (
        select(Membership.id).join(User, User.id == Membership.user_id).where(*filters)
    )
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    rows = db.execute(
        select(
            Membership,
            User.nickname,
            User.status,
            _episode_column(),
            _joined_column(),
            _exited_column(),
        )
        .join(User, User.id == Membership.user_id)
        .where(*filters)
        .order_by(*query.order_by())
        .offset((query.page - 1) * query.page_size)
        .limit(query.page_size)
    ).all()
    return rows, total


class InvitationService:
    def __init__(self, sessions: sessionmaker) -> None:
        self._sessions = sessions

    # -- administrator invitations -------------------------------------

    def invite(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        ledger_id: UUID,
        key: UUID,
        command: NewInvitation,
    ) -> tuple[Payload, bool, int]:
        with self._sessions.begin() as db:
            user, context = authorize_ledger_write(
                db, info, token, ledger_id, expected_epoch
            )
            context.require_admin()
            creation = Creation(
                "invite_member",
                f"{ledger_id}:{user.id}",
                key,
                fingerprint({"invitee_user_id": str(command.invitee_user_id)}),
            )
            prior = creation.find(db)
            if prior is not None:
                return prior, True, 200 if prior["existing"] else 201
            context.require_open()

            invitee = db.get(User, command.invitee_user_id)
            if invitee is None or invitee.status != "ENABLED":
                raise DomainError(
                    "VALIDATION_ERROR",
                    field="invitee_user_id",
                    reason="INVITEE_UNAVAILABLE",
                )
            already_member = db.scalar(
                select(Membership.id).where(
                    Membership.ledger_id == ledger_id,
                    Membership.user_id == invitee.id,
                    Membership.state == "ACTIVE",
                )
            )
            if already_member is not None:
                raise DomainError("ALREADY_MEMBER")

            now = now_utc()
            invitation_id = uuid4()
            inserted = db.scalar(
                insert(Invitation)
                .values(
                    id=invitation_id,
                    ledger_id=ledger_id,
                    inviter_user_id=user.id,
                    invitee_user_id=invitee.id,
                    inviter_nickname_snapshot=user.nickname,
                    invitee_nickname_snapshot=invitee.nickname,
                    ledger_name_snapshot=context.ledger.name,
                    status="PENDING_ACCEPTANCE",
                    version=1,
                    created_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=["ledger_id", "invitee_user_id"],
                    index_where=text(
                        "status IN ('PENDING_ACCEPTANCE', 'PENDING_CONFIRMATION')"
                    ),
                )
                .returning(Invitation.id)
            )
            if inserted is None:
                invitation = db.scalar(
                    select(Invitation).where(
                        Invitation.ledger_id == ledger_id,
                        Invitation.invitee_user_id == invitee.id,
                        Invitation.status.in_(UNFINISHED),
                    )
                )
                if invitation is None:
                    raise DomainError("REQUEST_IN_PROGRESS")
                result = {"invitation": _admin(invitation), "existing": True}
                creation.complete(db, result)
                return result, False, 200

            invitation = db.get(Invitation, invitation_id)
            assert invitation is not None
            _event(db, invitation, "INVITED", user.id)
            result = {"invitation": _admin(invitation), "existing": False}
            creation.complete(db, result)
            return result, False, 201

    def list_admin(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        query: InvitationQuery,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_admin()
            filters = [Invitation.ledger_id == ledger_id]
            if query.status is not None:
                filters.append(Invitation.status == query.status)
            if query.invitee_user_id is not None:
                filters.append(Invitation.invitee_user_id == query.invitee_user_id)
            total = db.scalar(
                select(func.count()).select_from(Invitation).where(*filters)
            )
            rows = db.scalars(
                select(Invitation)
                .where(*filters)
                .order_by(*query.order_by())
                .offset((query.page - 1) * query.page_size)
                .limit(query.page_size)
            ).all()
            return _page([_admin(row) for row in rows], query, total)

    def get_admin(
        self, info: RequestInfo, token: str | None, ledger_id: UUID, invitation_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_admin()
            invitation = db.scalar(
                select(Invitation).where(
                    Invitation.id == invitation_id, Invitation.ledger_id == ledger_id
                )
            )
            if invitation is None:
                raise DomainError("RESOURCE_NOT_FOUND")
            return _admin(invitation)

    # -- invitee operations --------------------------------------------

    def list_received(
        self, info: RequestInfo, token: str | None, query: InvitationQuery
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            filters = [Invitation.invitee_user_id == user.id]
            if query.status is not None:
                filters.append(Invitation.status == query.status)
            if query.ledger_id is not None:
                filters.append(Invitation.ledger_id == query.ledger_id)
            total = db.scalar(
                select(func.count()).select_from(Invitation).where(*filters)
            )
            rows = db.scalars(
                select(Invitation)
                .where(*filters)
                .order_by(*query.order_by())
                .offset((query.page - 1) * query.page_size)
                .limit(query.page_size)
            ).all()
            return _page([_received(row) for row in rows], query, total)

    def get_received(
        self, info: RequestInfo, token: str | None, invitation_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            invitation = db.scalar(
                select(Invitation).where(
                    Invitation.id == invitation_id,
                    Invitation.invitee_user_id == user.id,
                )
            )
            if invitation is None:
                raise DomainError("RESOURCE_NOT_FOUND")
            return _received(invitation)

    def _invitee_transition(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        invitation_id: UUID,
        expected_version: int,
        *,
        required_status: str,
        outcome: str,
        reason: str | None,
        allow_duplicate_accept: bool = False,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token, expected_epoch)
            ledger_id = db.scalar(
                select(Invitation.ledger_id).where(
                    Invitation.id == invitation_id,
                    Invitation.invitee_user_id == user.id,
                )
            )
            if ledger_id is None:
                raise DomainError("RESOURCE_NOT_FOUND")
            lock_ledger(db, ledger_id)
            invitation = _lock_invitation(db, invitation_id)
            if invitation.invitee_user_id != user.id:
                raise DomainError("RESOURCE_NOT_FOUND")
            if allow_duplicate_accept and invitation.status in (
                "PENDING_CONFIRMATION",
                "COMPLETED",
            ):
                consumed = invitation.version - (
                    1 if invitation.status == "PENDING_CONFIRMATION" else 2
                )
                if expected_version in (invitation.version, consumed):
                    return _received(invitation)
            if invitation.status != required_status:
                raise DomainError("INVITATION_STATE_CONFLICT")
            if expected_version != invitation.version:
                raise DomainError("VERSION_CONFLICT", field="expected_version")
            _require_open_ledger(db, invitation.ledger_id)

            now = now_utc()
            if outcome == "ACCEPT":
                invitation.status = "PENDING_CONFIRMATION"
                invitation.accepted_at = now
                kind = "ACCEPTED"
            else:
                invitation.status = "INVALIDATED"
                invitation.invalidated_at = now
                invitation.invalidated_reason = (
                    "INVITEE_WITHDREW" if outcome == "WITHDRAW" else "INVITEE_DECLINED"
                )
                invitation.reason = reason
                kind = "WITHDREW" if outcome == "WITHDRAW" else "DECLINED"
            invitation.version += 1
            _event(db, invitation, kind, user.id, reason)
            return _received(invitation)

    def accept(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        invitation_id: UUID,
        expected_version: int,
    ) -> Payload:
        return self._invitee_transition(
            info,
            token,
            expected_epoch,
            invitation_id,
            expected_version,
            required_status="PENDING_ACCEPTANCE",
            outcome="ACCEPT",
            reason=None,
            allow_duplicate_accept=True,
        )

    def decline(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        invitation_id: UUID,
        expected_version: int,
        reason: str | None,
    ) -> Payload:
        return self._invitee_transition(
            info,
            token,
            expected_epoch,
            invitation_id,
            expected_version,
            required_status="PENDING_ACCEPTANCE",
            outcome="DECLINE",
            reason=reason,
        )

    def withdraw(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        invitation_id: UUID,
        expected_version: int,
        reason: str | None,
    ) -> Payload:
        return self._invitee_transition(
            info,
            token,
            expected_epoch,
            invitation_id,
            expected_version,
            required_status="PENDING_CONFIRMATION",
            outcome="WITHDRAW",
            reason=reason,
        )

    # -- administrator decisions ---------------------------------------

    def confirm(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        ledger_id: UUID,
        invitation_id: UUID,
        expected_version: int,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = authorize_ledger_write(
                db, info, token, ledger_id, expected_epoch
            )
            context.require_admin()
            invitation = db.scalar(
                select(Invitation)
                .where(
                    Invitation.id == invitation_id, Invitation.ledger_id == ledger_id
                )
                .with_for_update()
            )
            if invitation is None:
                raise DomainError("RESOURCE_NOT_FOUND")
            if invitation.status == "COMPLETED":
                if expected_version in (invitation.version, invitation.version - 1):
                    return _completion(invitation, already_completed=True)
                raise DomainError("VERSION_CONFLICT", field="expected_version")
            context.require_open()
            if invitation.status != "PENDING_CONFIRMATION":
                raise DomainError("INVITATION_STATE_CONFLICT")
            if expected_version != invitation.version:
                raise DomainError("VERSION_CONFLICT", field="expected_version")

            invitee = db.get(User, invitation.invitee_user_id)
            if invitee is None or invitee.status != "ENABLED":
                raise DomainError("INVITATION_STATE_CONFLICT")
            membership = db.scalar(
                select(Membership)
                .where(
                    Membership.ledger_id == ledger_id,
                    Membership.user_id == invitee.id,
                )
                .with_for_update()
            )
            if membership is not None and membership.state == "ACTIVE":
                raise DomainError("ALREADY_MEMBER")

            now = now_utc()
            if membership is None:
                membership = Membership(
                    id=uuid4(),
                    ledger_id=ledger_id,
                    user_id=invitee.id,
                    state="ACTIVE",
                    role="MEMBER",
                    version=1,
                    created_at=now,
                )
                db.add(membership)
                db.flush()
            else:
                membership.state = "ACTIVE"
                membership.role = "MEMBER"
                membership.version += 1
            episode = MembershipEpisode(
                id=uuid4(), membership_id=membership.id, joined_at=now
            )
            db.add(episode)
            db.flush()

            invitation.status = "COMPLETED"
            invitation.completed_at = now
            invitation.version += 1
            invitation.confirmed_by_user_id = user.id
            invitation.joined_membership_id = membership.id
            invitation.joined_episode_id = episode.id
            invitation.joined_at = now
            _event(db, invitation, "CONFIRMED", user.id)
            append_ledger_event(
                db,
                context.ledger,
                user.id,
                "MEMBER_JOINED",
                now,
                {
                    "membership_id": str(membership.id),
                    "episode_id": str(episode.id),
                    "user_id": str(invitee.id),
                    "invitation_id": str(invitation.id),
                    "after": "ACTIVE",
                    "role": "MEMBER",
                    "membership_version": membership.version,
                },
            )
            return _completion(invitation, already_completed=False)

    def cancel(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        ledger_id: UUID,
        invitation_id: UUID,
        expected_version: int,
        reason: str | None,
    ) -> Payload:
        return self._admin_invalidate(
            info,
            token,
            expected_epoch,
            ledger_id,
            invitation_id,
            expected_version,
            reason,
            from_status=UNFINISHED,
            code="ADMIN_CANCELLED",
            kind="CANCELLED",
        )

    def reject(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        ledger_id: UUID,
        invitation_id: UUID,
        expected_version: int,
        reason: str | None,
    ) -> Payload:
        return self._admin_invalidate(
            info,
            token,
            expected_epoch,
            ledger_id,
            invitation_id,
            expected_version,
            reason,
            from_status=("PENDING_CONFIRMATION",),
            code="ADMIN_REJECTED",
            kind="REJECTED",
        )

    def _admin_invalidate(
        self,
        info: RequestInfo,
        token: str | None,
        expected_epoch: str,
        ledger_id: UUID,
        invitation_id: UUID,
        expected_version: int,
        reason: str | None,
        *,
        from_status: tuple[str, ...],
        code: str,
        kind: str,
    ) -> Payload:
        text_reason = _required_reason(reason)
        with self._sessions.begin() as db:
            user, context = authorize_ledger_write(
                db, info, token, ledger_id, expected_epoch
            )
            context.require_admin()
            context.require_open()
            invitation = db.scalar(
                select(Invitation)
                .where(
                    Invitation.id == invitation_id, Invitation.ledger_id == ledger_id
                )
                .with_for_update()
            )
            if invitation is None:
                raise DomainError("RESOURCE_NOT_FOUND")
            if invitation.status not in from_status:
                raise DomainError("INVITATION_STATE_CONFLICT")
            if expected_version != invitation.version:
                raise DomainError("VERSION_CONFLICT", field="expected_version")
            invitation.status = "INVALIDATED"
            invitation.invalidated_at = now_utc()
            invitation.invalidated_reason = code
            invitation.reason = text_reason
            invitation.version += 1
            _event(db, invitation, kind, user.id, text_reason)
            return _admin(invitation)

    # -- members --------------------------------------------------------

    def list_members(
        self,
        info: RequestInfo,
        token: str | None,
        ledger_id: UUID,
        query: MemberQuery,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            rows, total = _member_rows(db, ledger_id, query)
            return _page([_member_dto(*row) for row in rows], query, total)

    def my_membership(
        self, info: RequestInfo, token: str | None, ledger_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_context(db, user.id, ledger_id)
            context.require_member()
            episode = db.scalar(
                select(MembershipEpisode).where(
                    MembershipEpisode.id == context.episode_id
                )
            )
            assert episode is not None
            return _member_dto(
                context.membership,
                user.nickname,
                user.status,
                episode.id,
                episode.joined_at,
                episode.exited_at,
            )
