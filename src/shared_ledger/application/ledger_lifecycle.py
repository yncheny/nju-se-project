"""Ledger metadata, closure and member lifecycle in the ledger write scope."""

from collections import Counter
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from shared_ledger.domain.errors import DomainError
from shared_ledger.storage.models import (
    LedgerEvent,
    Membership,
    MembershipEpisode,
    User,
)

from .access import (
    LedgerContext,
    authorize_ledger_write,
    load_context,
    load_guarded_context,
    lock_ledger,
)
from .common import Payload, RequestInfo, now_utc, timestamp
from .event_writes import append_ledger_event
from .identity import authorized
from .invitations import _member_dto, invalidate_open_invitations
from .ledgers import _detail
from .obligations import check_obligations, effective_admins
from .settlements import end_requests_for_lost_admin


def _version(actual: int, expected: int) -> None:
    if actual != expected:
        raise DomainError("VERSION_CONFLICT", field="expected_version")


def _event(
    db: Session, context: LedgerContext, kind: str, now: datetime, payload: Payload
) -> None:
    append_ledger_event(
        db, context.ledger, context.membership.user_id, kind, now, payload
    )


def _context_detail(context: LedgerContext) -> Payload:
    return _detail(
        context.ledger,
        context.membership,
        context.episode_id,
        context.active_member_count,
    )


def _blockers(counts: Counter[str]) -> list[Payload]:
    return [{"code": code, "count": count} for code, count in counts.items() if count]


def _exit_receipt(ledger_id: UUID, episode: MembershipEpisode) -> Payload:
    return {
        "ledger_id": str(ledger_id),
        "membership_id": str(episode.membership_id),
        "episode_id": str(episode.id),
        "state": "EXITED",
        "exited_at": timestamp(episode.exited_at),
    }


class LedgerLifecycleService:
    def __init__(self, sessions: sessionmaker) -> None:
        self._sessions = sessions

    def update(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        expected_version: int,
        changes: dict[str, str | None],
    ) -> Payload:
        with self._sessions.begin() as db:
            _, context = authorize_ledger_write(db, info, token, ledger_id, epoch)
            context.require_admin()
            context.require_open()
            ledger = context.ledger
            _version(ledger.version, expected_version)
            diff = {}
            for field in ("name", "description"):
                if (
                    field in changes
                    and (before := getattr(ledger, field)) != changes[field]
                ):
                    diff[field] = {"before": before, "after": changes[field]}
                    setattr(ledger, field, changes[field])
            if diff:
                now = now_utc()
                ledger.version += 1
                ledger.updated_at = now
                _event(db, context, "LEDGER_UPDATED", now, {"changes": diff})
            return _context_detail(context)

    def closure_check(
        self, info: RequestInfo, token: str | None, ledger_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_guarded_context(db, user.id, ledger_id, read=True)
            context.require_admin()
            context.require_open()
            blockers = _blockers(check_obligations(db, ledger_id))
            return {
                "ledger_version": context.ledger.version,
                "can_close": not blockers,
                "blockers": blockers,
                "checked_at": timestamp(now_utc()),
            }

    def close(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        expected_version: int,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = authorize_ledger_write(db, info, token, ledger_id, epoch)
            context.require_admin()
            context.require_open()
            ledger = context.ledger
            _version(ledger.version, expected_version)
            counts = check_obligations(db, ledger_id)
            if any(counts.values()):
                raise DomainError("LEDGER_CLOSE_BLOCKED", blockers=counts)
            now = now_utc()
            ledger.status = "CLOSED"
            ledger.closed_at = ledger.updated_at = now
            ledger.version += 1
            invalidate_open_invitations(db, ledger_id, user.id, now)
            _event(
                db, context, "LEDGER_CLOSED", now, {"before": "OPEN", "after": "CLOSED"}
            )
            return _context_detail(context)

    def change_role(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        membership_id: UUID,
        expected_version: int,
        role: str,
    ) -> Payload:
        with self._sessions.begin() as db:
            user, context = authorize_ledger_write(db, info, token, ledger_id, epoch)
            context.require_admin()
            context.require_open()
            row = db.execute(
                select(Membership, User, MembershipEpisode)
                .join(User, User.id == Membership.user_id)
                .outerjoin(
                    MembershipEpisode,
                    (MembershipEpisode.membership_id == Membership.id)
                    & MembershipEpisode.exited_at.is_(None),
                )
                .where(
                    Membership.id == membership_id, Membership.ledger_id == ledger_id
                )
            ).one_or_none()
            if row is None:
                raise DomainError("RESOURCE_NOT_FOUND")
            target, account, episode = row
            if target.user_id == user.id:
                raise DomainError("SELF_ROLE_CHANGE_FORBIDDEN")
            if target.state != "ACTIVE" or episode is None:
                raise DomainError("MEMBER_STATE_CONFLICT")
            _version(target.version, expected_version)
            before = target.role
            if before != role:
                now = now_utc()
                if before == "ADMIN":
                    if not effective_admins(db, ledger_id).difference({target.user_id}):
                        raise DomainError("LAST_EFFECTIVE_ADMIN")
                    end_requests_for_lost_admin(
                        db, ledger_id, target.user_id, user.id, now
                    )
                target.role = role
                target.version += 1
                _event(
                    db,
                    context,
                    "MEMBER_ROLE_CHANGED",
                    now,
                    {
                        "membership_id": str(target.id),
                        "episode_id": str(episode.id),
                        "user_id": str(target.user_id),
                        "before": before,
                        "after": role,
                        "membership_version": target.version,
                    },
                )
            return _member_dto(
                target,
                account.nickname,
                account.status,
                episode.id,
                episode.joined_at,
                None,
            )

    def exit_check(
        self, info: RequestInfo, token: str | None, ledger_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token)
            context = load_guarded_context(db, user.id, ledger_id, read=True)
            context.require_open()
            blockers = _blockers(check_obligations(db, ledger_id, user_id=user.id))
            return {
                "membership_id": str(context.membership.id),
                "membership_version": context.membership.version,
                "episode_id": str(context.episode_id),
                "can_exit": not blockers,
                "blockers": blockers,
                "checked_at": timestamp(now_utc()),
            }

    def exit(
        self,
        info: RequestInfo,
        token: str | None,
        epoch: str,
        ledger_id: UUID,
        expected_version: int,
        expected_episode_id: UUID,
    ) -> Payload:
        with self._sessions.begin() as db:
            user = authorized(db, info, token, epoch)
            own_membership = select(Membership).where(
                Membership.ledger_id == ledger_id, Membership.user_id == user.id
            )
            if db.scalar(own_membership.with_only_columns(Membership.id)) is None:
                raise DomainError("RESOURCE_NOT_FOUND")
            lock_ledger(db, ledger_id)
            member = db.scalars(own_membership).one()
            if member.state == "EXITED":
                episode = self._replay_exit(
                    db, member, expected_version, expected_episode_id
                )
                return _exit_receipt(ledger_id, episode)

            context = load_context(db, user.id, ledger_id)
            context.require_open()
            _version(member.version, expected_version)
            if context.episode_id != expected_episode_id:
                raise DomainError("VERSION_CONFLICT", field="expected_episode_id")
            counts = check_obligations(db, ledger_id, user_id=user.id)
            if counts["LAST_EFFECTIVE_ADMIN"]:
                raise DomainError("LAST_EFFECTIVE_ADMIN", blockers=counts)
            if any(counts.values()):
                raise DomainError("MEMBER_EXIT_BLOCKED", blockers=counts)

            episode = db.get(MembershipEpisode, context.episode_id)
            if episode is None:
                raise DomainError("DEPENDENCY_UNAVAILABLE")
            now = now_utc()
            episode.exited_at = now
            member.state = "EXITED"
            member.version += 1
            if member.role == "ADMIN":
                end_requests_for_lost_admin(db, ledger_id, user.id, user.id, now)
            _event(
                db,
                context,
                "MEMBER_EXITED",
                now,
                {
                    "membership_id": str(member.id),
                    "episode_id": str(episode.id),
                    "before": "ACTIVE",
                    "after": "EXITED",
                    "version_before": expected_version,
                    "membership_version": member.version,
                },
            )
            return _exit_receipt(ledger_id, episode)

    @staticmethod
    def _replay_exit(
        db: Session,
        member: Membership,
        expected_version: int,
        episode_id: UUID,
    ) -> MembershipEpisode:
        if member.version != expected_version + 1:
            raise DomainError("RESOURCE_NOT_FOUND")
        episode = db.scalar(
            select(MembershipEpisode)
            .join(
                LedgerEvent, LedgerEvent.payload["episode_id"].astext == str(episode_id)
            )
            .where(
                LedgerEvent.ledger_id == member.ledger_id,
                LedgerEvent.actor_user_id == member.user_id,
                LedgerEvent.kind == "MEMBER_EXITED",
                LedgerEvent.payload["version_before"].astext == str(expected_version),
                MembershipEpisode.id == episode_id,
                MembershipEpisode.membership_id == member.id,
                MembershipEpisode.exited_at.is_not(None),
            )
        )
        if episode is None:
            raise DomainError("RESOURCE_NOT_FOUND")
        return episode
