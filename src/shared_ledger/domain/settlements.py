"""Settlement balances, generation plans and state transitions."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from uuid import UUID

from .errors import DomainError, invalid


class SettlementStatus(StrEnum):
    PENDING_PAYMENT = "PENDING_PAYMENT"
    PENDING_RECEIPT = "PENDING_RECEIPT"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class RequestKind(StrEnum):
    CANCEL_SETTLEMENT = "CANCEL_SETTLEMENT"
    REVOKE_PAYMENT_MARK = "REVOKE_PAYMENT_MARK"


class RequestStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CLOSED = "CLOSED"


ACTIVE_STATUSES = (SettlementStatus.PENDING_PAYMENT, SettlementStatus.PENDING_RECEIPT)


@dataclass(frozen=True, slots=True)
class Balance:
    user_id: UUID
    target_cents: int
    paid_cents: int
    refunded_cents: int

    @property
    def balance_cents(self) -> int:
        """Positive: the participant still owes the payer."""
        return self.target_cents - self.paid_cents + self.refunded_cents


def compute_balances(
    payer_user_id: UUID,
    targets: Mapping[UUID, int],
    completed: Iterable[tuple[UUID, UUID, int]],
) -> dict[UUID, Balance]:
    payments = list(completed)
    balances: dict[UUID, Balance] = {}
    for user_id, target in targets.items():
        if user_id == payer_user_id:
            continue
        paid = sum(
            amount
            for source, destination, amount in payments
            if source == user_id and destination == payer_user_id
        )
        refunded = sum(
            amount
            for source, destination, amount in payments
            if source == payer_user_id and destination == user_id
        )
        balances[user_id] = Balance(user_id, target, paid, refunded)
    return balances


def plan_settlements(
    payer_user_id: UUID, balances: Mapping[UUID, Balance]
) -> list[tuple[UUID, UUID, int]]:
    """Return directed (payer, payee, cents) obligations for non-zero balances."""
    plan = []
    for user_id in sorted(balances):
        balance = balances[user_id]
        if balance.balance_cents > 0:
            plan.append((user_id, payer_user_id, balance.balance_cents))
        elif balance.balance_cents < 0:
            plan.append((payer_user_id, user_id, -balance.balance_cents))
    return plan


@dataclass(frozen=True, slots=True)
class Settlement:
    id: UUID
    ledger_id: UUID
    root_record_id: UUID
    generation_id: UUID
    payer_user_id: UUID
    payee_user_id: UUID
    amount_cents: int
    status: SettlementStatus = SettlementStatus.PENDING_PAYMENT
    version: int = 1
    payment_mark_round: int = 0

    def _check_version(self, expected_version: int) -> None:
        if expected_version != self.version:
            raise DomainError("VERSION_CONFLICT", field="expected_version")

    def _check_round(self, expected_round: int) -> None:
        if expected_round != self.payment_mark_round:
            raise DomainError("PAYMENT_ROUND_MISMATCH", field="payment_mark_round")

    def _require_status(self, expected: SettlementStatus) -> None:
        if self.status is not expected:
            raise DomainError("SETTLEMENT_STATE_CONFLICT")

    def mark_paid(self, user_id: UUID, expected_version: int) -> "Settlement":
        if user_id != self.payer_user_id:
            raise DomainError("FORBIDDEN")
        self._check_version(expected_version)
        self._require_status(SettlementStatus.PENDING_PAYMENT)
        return replace(
            self,
            status=SettlementStatus.PENDING_RECEIPT,
            version=self.version + 1,
            payment_mark_round=self.payment_mark_round + 1,
        )

    def confirm_receipt(
        self, user_id: UUID, expected_version: int, expected_round: int
    ) -> "Settlement":
        if user_id != self.payee_user_id:
            raise DomainError("FORBIDDEN")
        self._check_version(expected_version)
        self._check_round(expected_round)
        self._require_status(SettlementStatus.PENDING_RECEIPT)
        return replace(
            self, status=SettlementStatus.COMPLETED, version=self.version + 1
        )

    def report_not_received(
        self, user_id: UUID, expected_version: int, expected_round: int, reason: str
    ) -> "Settlement":
        if user_id != self.payee_user_id:
            raise DomainError("FORBIDDEN")
        self._check_version(expected_version)
        self._check_round(expected_round)
        self._require_status(SettlementStatus.PENDING_RECEIPT)
        if not reason.strip() or len(reason) > 500:
            raise invalid("reason")
        return replace(self, version=self.version + 1)

    def cancel(self, expected_version: int) -> "Settlement":
        self._check_version(expected_version)
        self._require_status(SettlementStatus.PENDING_PAYMENT)
        return replace(
            self, status=SettlementStatus.CANCELLED, version=self.version + 1
        )

    def revoke_payment_mark(
        self, expected_version: int, expected_round: int
    ) -> "Settlement":
        self._check_version(expected_version)
        self._check_round(expected_round)
        self._require_status(SettlementStatus.PENDING_RECEIPT)
        return replace(
            self, status=SettlementStatus.PENDING_PAYMENT, version=self.version + 1
        )

    def append_note(
        self, user_id: UUID, expected_version: int, reason: str
    ) -> "Settlement":
        if user_id not in (self.payer_user_id, self.payee_user_id):
            raise DomainError("FORBIDDEN")
        self._check_version(expected_version)
        self._require_status(SettlementStatus.COMPLETED)
        if not reason.strip() or len(reason) > 500:
            raise invalid("reason")
        return replace(self, version=self.version + 1)
