"""Common use-case data and idempotent creation receipts."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest, digest
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from shared_ledger.domain.errors import DomainError
from shared_ledger.storage.models import CreationReceipt, InstanceControl

Payload = dict[str, Any]


def now_utc() -> datetime:
    return datetime.now(UTC)


def timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().removesuffix("+00:00") + "Z"


@dataclass(slots=True)
class RequestInfo:
    request_id: UUID = field(default_factory=uuid4)
    instance_id: UUID | None = None
    business_epoch: int | None = None

    def metadata(self) -> Payload:
        return {
            "request_id": str(self.request_id),
            "instance_id": str(self.instance_id) if self.instance_id else None,
            "business_epoch": (
                str(self.business_epoch) if self.business_epoch is not None else None
            ),
            "server_time": timestamp(now_utc()),
        }


def control(
    db: Session, info: RequestInfo, *, lock: bool = True, track_request: bool = True
) -> InstanceControl:
    statement = select(InstanceControl).where(InstanceControl.id == 1)
    if lock:
        statement = statement.with_for_update(read=True)
    instance = db.scalar(statement)
    if instance is None:
        raise DomainError("DEPENDENCY_UNAVAILABLE")
    info.instance_id = instance.instance_id
    info.business_epoch = instance.business_epoch
    if track_request:
        db.info["request_id"] = info.request_id
    return instance


def require_normal(instance: InstanceControl) -> None:
    if instance.service_mode != "NORMAL":
        code = (
            "SERVICE_BLOCKED"
            if instance.service_mode == "BLOCKED"
            else "SERVICE_MAINTENANCE"
        )
        raise DomainError(code)


def fingerprint(body: Payload, *, key: bytes | None = None) -> str:
    serialized = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    if key is not None:
        return digest(key, serialized, "sha256").hex()
    return sha256(serialized).hexdigest()


@dataclass(frozen=True, slots=True)
class Creation:
    operation: str
    scope: str
    key: UUID
    fingerprint: str

    def find(self, db: Session) -> Payload | None:
        # Separate requests claiming the same key cannot both apply its effects.
        identity = f"creation:{self.operation}:{self.scope}:{self.key}"
        locked = db.scalar(
            select(func.pg_try_advisory_xact_lock(func.hashtextextended(identity, 0)))
        )
        if not locked:
            raise DomainError("REQUEST_IN_PROGRESS")
        prior = db.get(CreationReceipt, (self.operation, self.scope, self.key))
        if prior is None:
            return None
        if not compare_digest(prior.fingerprint, self.fingerprint):
            raise DomainError("IDEMPOTENCY_KEY_REUSED")
        return prior.result

    def complete(self, db: Session, result: Payload) -> None:
        db.add(
            CreationReceipt(
                operation=self.operation,
                scope=self.scope,
                submission_key=self.key,
                fingerprint=self.fingerprint,
                result=result,
            )
        )
