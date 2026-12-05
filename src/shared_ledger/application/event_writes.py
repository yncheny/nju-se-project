"""Append events that do not already have a dedicated domain event table."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from shared_ledger.storage.models import Ledger, LedgerEvent

from .common import Payload


def append_ledger_event(
    db: Session,
    ledger: Ledger,
    actor_id: UUID,
    kind: str,
    at: datetime,
    payload: Payload,
) -> None:
    db.add(
        LedgerEvent(
            id=uuid4(),
            ledger_id=ledger.id,
            actor_user_id=actor_id,
            kind=kind,
            ledger_version=ledger.version,
            created_at=at,
            payload=payload,
            request_id=db.info.get("request_id"),
        )
    )
