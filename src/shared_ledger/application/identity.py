"""Registration, login and revocable server-side sessions."""

from dataclasses import asdict, dataclass, field
from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe
from threading import BoundedSemaphore
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from shared_ledger.domain.errors import DomainError, invalid
from shared_ledger.storage.models import (
    AgreementAcceptance,
    IdentityEvent,
    InstanceControl,
    User,
    UserSession,
)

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
from .policies import Agreements
from .throttle import LoginThrottle

_IDLE_TIMEOUT = timedelta(minutes=30)
_ABSOLUTE_TIMEOUT = timedelta(hours=24)
_WEAK_PASSWORDS = frozenset(
    {"passwordpassword", "123456789012345", "qwertyuiopasdfgh", "1234567890abcdef"}
)


@dataclass(frozen=True, slots=True)
class Registration:
    username: str
    nickname: str
    phone: str | None
    agreements: Agreements
    password: str = field(repr=False)


def _token_digest(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()


def _identity(user: User) -> Payload:
    return {
        "id": str(user.id),
        "username": user.username,
        "nickname": user.nickname,
        "platform_role": user.platform_role,
    }


def _session_summary(session: UserSession, *, is_current: bool) -> Payload:
    expired = now_utc() >= min(session.idle_expires_at, session.absolute_expires_at)
    if session.revoked_at is not None:
        status = "REVOKED"
    else:
        status = "EXPIRED" if expired else "ACTIVE"
    return {
        "id": str(session.id),
        "status": status,
        "created_at": timestamp(session.created_at),
        "last_active_at": timestamp(session.last_active_at),
        "idle_expires_at": timestamp(session.idle_expires_at),
        "absolute_expires_at": timestamp(session.absolute_expires_at),
        "revoked_at": timestamp(session.revoked_at),
        "revocation_reason": session.revocation_reason,
        "is_current": is_current,
    }


def _record_acceptance(
    db: Session, user_id: UUID, agreements: Agreements, operation: str
) -> None:
    db.add(
        AgreementAcceptance(
            id=uuid4(),
            user_id=user_id,
            operation=operation,
            accepted_at=now_utc(),
            user_agreement_version=agreements.user_agreement_version,
            privacy_policy_version=agreements.privacy_policy_version,
        )
    )


def authenticate(
    db: Session, instance: InstanceControl, token: str | None, *, renew: bool = True
) -> tuple[User, UserSession]:
    if token is None:
        raise DomainError("AUTH_REQUIRED")
    digest = _token_digest(token)
    user_id = db.scalar(
        select(UserSession.user_id).where(UserSession.token_digest == digest)
    )
    if user_id is None:
        raise DomainError("AUTH_REQUIRED")
    # Locks follow instance -> user -> session, including logout.
    user = db.get(User, user_id, with_for_update={"read": True})
    if user is None or user.status != "ENABLED":
        raise DomainError("AUTH_REQUIRED")
    session = db.scalar(
        select(UserSession).where(UserSession.token_digest == digest).with_for_update()
    )
    now = now_utc()
    if (
        session is None
        or session.revoked_at is not None
        or now >= min(session.idle_expires_at, session.absolute_expires_at)
        or session.credential_version != user.credential_version
        or session.session_epoch != user.session_epoch
        or session.auth_epoch != instance.auth_epoch
    ):
        raise DomainError("AUTH_REQUIRED")
    if renew and now > session.last_active_at:
        session.last_active_at = now
        session.idle_expires_at = min(now + _IDLE_TIMEOUT, session.absolute_expires_at)
    return user, session


def authorized(
    db: Session,
    info: RequestInfo,
    token: str | None,
    expected_epoch: str | None = None,
) -> User:
    """Authenticate a business request and enforce the instance-wide gate."""
    instance = control(db, info)
    require_normal(instance)
    user, _session = authenticate(db, instance, token)
    if expected_epoch is not None and expected_epoch != str(instance.business_epoch):
        raise DomainError("BUSINESS_EPOCH_MISMATCH")
    return user


class IdentityService:
    def __init__(self, sessions: sessionmaker, receipt_key: bytes) -> None:
        self._sessions = sessions
        self._receipt_key = receipt_key
        self._passwords = PasswordHasher()
        self._dummy_hash = self._passwords.hash(token_urlsafe(32))
        self._password_slots = BoundedSemaphore(4)
        self._throttle = LoginThrottle()

    def register(
        self, info: RequestInfo, command: Registration, key: UUID
    ) -> tuple[Payload, bool]:
        if command.password.casefold() in _WEAK_PASSWORDS | {command.username}:
            raise invalid("password")
        creation = Creation(
            "register",
            command.username,
            key,
            fingerprint(asdict(command), key=self._receipt_key),
        )
        with self._password_slots:
            password_hash = self._passwords.hash(command.password)
        with self._sessions.begin() as db:
            require_normal(control(db, info))
            prior = creation.find(db)
            if prior is not None:
                return prior, True
            command.agreements.require_current()
            now = now_utc()
            user_id = db.scalar(
                insert(User)
                .values(
                    id=uuid4(),
                    username=command.username,
                    nickname=command.nickname,
                    phone=command.phone,
                    password_hash=password_hash,
                    status="ENABLED",
                    platform_role="USER",
                    profile_version=1,
                    account_version=1,
                    credential_version=1,
                    session_epoch=1,
                    security_version=1,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=[User.username])
                .returning(User.id)
            )
            if user_id is None:
                raise DomainError("USERNAME_UNAVAILABLE")
            _record_acceptance(db, user_id, command.agreements, "REGISTER")
            db.add(
                IdentityEvent(
                    id=uuid4(), user_id=user_id, kind="REGISTERED", created_at=now
                )
            )
            result = {
                "user_id": str(user_id),
                "username": command.username,
                "login_required": True,
            }
            creation.complete(db, result)
            return result, False

    def login(
        self,
        info: RequestInfo,
        username: str,
        password: str,
        agreements: Agreements,
        *,
        source: str,
    ) -> Payload:
        agreements.require_current()
        self._throttle.start(source, username)
        failed = None
        try:
            result = self._login(info, username, password, agreements)
            failed = False
            return result
        except DomainError as exc:
            if exc.code == "INVALID_CREDENTIALS":
                failed = True
            raise
        finally:
            self._throttle.finish(username, failed=failed)

    def _login(
        self, info: RequestInfo, username: str, password: str, agreements: Agreements
    ) -> Payload:
        with self._sessions() as db:
            instance = control(db, info, lock=False)
            auth_epoch = instance.auth_epoch
            known = db.scalar(select(User).where(User.username == username))
        stored_hash = known.password_hash if known is not None else self._dummy_hash
        try:
            with self._password_slots:
                self._passwords.verify(stored_hash, password)
        except VerifyMismatchError as exc:
            raise DomainError("INVALID_CREDENTIALS") from exc
        if known is None or known.status != "ENABLED":
            raise DomainError("INVALID_CREDENTIALS")

        with self._sessions.begin() as db:
            instance = control(db, info)
            user = db.get(User, known.id, with_for_update={"read": True})
            if (
                user is None
                or user.status != "ENABLED"
                or user.credential_version != known.credential_version
                or user.session_epoch != known.session_epoch
                or user.account_version != known.account_version
                or instance.auth_epoch != auth_epoch
            ):
                raise DomainError("INVALID_CREDENTIALS")
            if user.platform_role != "PLATFORM_ADMIN":
                require_normal(instance)
            agreements.require_current()
            now = now_utc()
            token = token_urlsafe(32)
            session = UserSession(
                id=uuid4(),
                user_id=user.id,
                token_digest=_token_digest(token),
                credential_version=user.credential_version,
                session_epoch=user.session_epoch,
                auth_epoch=instance.auth_epoch,
                created_at=now,
                last_active_at=now,
                idle_expires_at=now + _IDLE_TIMEOUT,
                absolute_expires_at=now + _ABSOLUTE_TIMEOUT,
            )
            db.add(session)
            db.flush()
            _record_acceptance(db, user.id, agreements, "LOGIN")
            db.add(
                IdentityEvent(
                    id=uuid4(),
                    user_id=user.id,
                    session_id=session.id,
                    kind="LOGGED_IN",
                    created_at=now,
                )
            )
            return {
                "token_type": "Bearer",
                "session_token": token,
                "user": _identity(user),
                "session": _session_summary(session, is_current=True),
            }

    def profile(self, info: RequestInfo, token: str | None) -> Payload:
        with self._sessions.begin() as db:
            instance = control(db, info)
            require_normal(instance)
            user, _ = authenticate(db, instance, token)
            return {
                **_identity(user),
                "phone": user.phone,
                "avatar": None,
                "account_status": user.status,
                "version": user.profile_version,
                "created_at": timestamp(user.created_at),
                "updated_at": timestamp(user.updated_at),
            }

    def get_session(
        self, info: RequestInfo, token: str | None, session_id: UUID
    ) -> Payload:
        with self._sessions.begin() as db:
            instance = control(db, info)
            require_normal(instance)
            user, current = authenticate(db, instance, token)
            session = db.get(UserSession, session_id)
            if session is None or session.user_id != user.id:
                raise DomainError("RESOURCE_NOT_FOUND")
            return _session_summary(session, is_current=session.id == current.id)

    def logout(self, info: RequestInfo, token: str | None) -> None:
        with self._sessions.begin() as db:
            instance = control(db, info)
            try:
                user, session = authenticate(db, instance, token, renew=False)
            except DomainError as exc:
                if exc.code == "AUTH_REQUIRED":
                    return
                raise
            now = now_utc()
            session.revoked_at = now
            session.revocation_reason = "LOGOUT_CURRENT"
            db.add(
                IdentityEvent(
                    id=uuid4(),
                    user_id=user.id,
                    session_id=session.id,
                    kind="LOGGED_OUT",
                    created_at=now,
                )
            )
