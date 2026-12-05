"""Relational entities for identity and the initial ledger workflow."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    MetaData,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {datetime: DateTime(timezone=True)}


class InstanceControl(Base):
    __tablename__ = "instance_control"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("business_epoch > 0 AND auth_epoch > 0", name="epochs"),
        CheckConstraint(
            "service_mode IN ('NORMAL', 'MAINTENANCE', 'BLOCKED')", name="service_mode"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    instance_id: Mapped[UUID] = mapped_column(unique=True)
    business_epoch: Mapped[int] = mapped_column(BigInteger)
    auth_epoch: Mapped[int] = mapped_column(BigInteger)
    service_mode: Mapped[str] = mapped_column(String(16))


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("status IN ('ENABLED', 'DISABLED')", name="status"),
        CheckConstraint("platform_role IN ('USER', 'PLATFORM_ADMIN')", name="role"),
        CheckConstraint("username ~ '^[a-z0-9_]{3,32}$'", name="username"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(32), unique=True)
    nickname: Mapped[str] = mapped_column(String(32))
    phone: Mapped[str | None] = mapped_column(String(21))
    password_hash: Mapped[str] = mapped_column(String(256))
    status: Mapped[str] = mapped_column(String(16))
    platform_role: Mapped[str] = mapped_column(String(16))
    profile_version: Mapped[int] = mapped_column(BigInteger)
    account_version: Mapped[int] = mapped_column(BigInteger)
    credential_version: Mapped[int] = mapped_column(BigInteger)
    session_epoch: Mapped[int] = mapped_column(BigInteger)
    security_version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class UserSession(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint(
            "created_at <= last_active_at AND last_active_at <= idle_expires_at "
            "AND idle_expires_at <= absolute_expires_at",
            name="time_order",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    token_digest: Mapped[str] = mapped_column(String(64), unique=True)
    credential_version: Mapped[int] = mapped_column(BigInteger)
    session_epoch: Mapped[int] = mapped_column(BigInteger)
    auth_epoch: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime]
    last_active_at: Mapped[datetime]
    idle_expires_at: Mapped[datetime]
    absolute_expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    revocation_reason: Mapped[str | None] = mapped_column(String(32))


class AgreementAcceptance(Base):
    __tablename__ = "agreement_acceptances"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    user_agreement_version: Mapped[str] = mapped_column(String(64))
    privacy_policy_version: Mapped[str] = mapped_column(String(64))
    operation: Mapped[str] = mapped_column(String(16))
    accepted_at: Mapped[datetime]


class IdentityEvent(Base):
    __tablename__ = "identity_events"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    session_id: Mapped[UUID | None] = mapped_column(ForeignKey("sessions.id"))
    kind: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime]


class Ledger(Base):
    __tablename__ = "ledgers"
    __table_args__ = (CheckConstraint("status IN ('OPEN', 'CLOSED')", name="status"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(BigInteger)
    created_by_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    closed_at: Mapped[datetime | None]


class Membership(Base):
    __tablename__ = "ledger_members"
    __table_args__ = (
        UniqueConstraint("ledger_id", "user_id"),
        CheckConstraint("role IN ('ADMIN', 'MEMBER')", name="role"),
        CheckConstraint("state IN ('ACTIVE', 'EXITED')", name="state"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    ledger_id: Mapped[UUID] = mapped_column(ForeignKey("ledgers.id"))
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    state: Mapped[str] = mapped_column(String(16))
    role: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime]


class MembershipEpisode(Base):
    __tablename__ = "membership_episodes"
    __table_args__ = (
        Index(
            "uq_membership_episodes_open",
            "membership_id",
            unique=True,
            postgresql_where=text("exited_at IS NULL"),
        ),
        CheckConstraint(
            "exited_at IS NULL OR exited_at >= joined_at", name="time_order"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    membership_id: Mapped[UUID] = mapped_column(ForeignKey("ledger_members.id"))
    joined_at: Mapped[datetime]
    exited_at: Mapped[datetime | None]


class Invitation(Base):
    __tablename__ = "invitations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING_ACCEPTANCE', 'PENDING_CONFIRMATION', "
            "'COMPLETED', 'INVALIDATED')",
            name="status",
        ),
        CheckConstraint(
            "(status = 'COMPLETED') = (completed_at IS NOT NULL)", name="completion"
        ),
        CheckConstraint(
            "(status = 'INVALIDATED') = (invalidated_at IS NOT NULL)",
            name="invalidation",
        ),
        CheckConstraint(
            "status <> 'INVALIDATED' OR invalidated_reason IS NOT NULL",
            name="invalidation_reason",
        ),
        Index(
            "uq_invitations_unfinished",
            "ledger_id",
            "invitee_user_id",
            unique=True,
            postgresql_where=text(
                "status IN ('PENDING_ACCEPTANCE', 'PENDING_CONFIRMATION')"
            ),
        ),
        Index(
            "ix_invitations_invitee_user_id_created_at",
            "invitee_user_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    ledger_id: Mapped[UUID] = mapped_column(ForeignKey("ledgers.id"))
    inviter_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    invitee_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    inviter_nickname_snapshot: Mapped[str] = mapped_column(String(32))
    invitee_nickname_snapshot: Mapped[str] = mapped_column(String(32))
    ledger_name_snapshot: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24))
    version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime]
    accepted_at: Mapped[datetime | None]
    completed_at: Mapped[datetime | None]
    invalidated_at: Mapped[datetime | None]
    invalidated_reason: Mapped[str | None] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(500))
    confirmed_by_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    joined_membership_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("ledger_members.id")
    )
    joined_episode_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("membership_episodes.id")
    )
    joined_at: Mapped[datetime | None]


class InvitationEvent(Base):
    __tablename__ = "invitation_events"
    __table_args__ = (
        Index(
            "ix_invitation_events_invitation_id_created_at",
            "invitation_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    invitation_id: Mapped[UUID] = mapped_column(ForeignKey("invitations.id"))
    kind: Mapped[str] = mapped_column(String(24))
    actor_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    version: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime]
    request_id: Mapped[UUID | None]


class LedgerEvent(Base):
    __tablename__ = "ledger_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["ledger_id", "actor_user_id"],
            ["ledger_members.ledger_id", "ledger_members.user_id"],
        ),
        Index("ix_ledger_events_ledger_id_created_at", "ledger_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    ledger_id: Mapped[UUID]
    actor_user_id: Mapped[UUID]
    kind: Mapped[str] = mapped_column(String(32))
    ledger_version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime]
    payload: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    request_id: Mapped[UUID | None]


class Record(Base):
    __tablename__ = "records"
    __table_args__ = (
        CheckConstraint("kind IN ('ORDINARY', 'CORRECTION')", name="kind"),
        CheckConstraint("entry_type IN ('EXPENSE', 'INCOME')", name="entry_type"),
        CheckConstraint(
            "status IN ('PENDING_REVIEW', 'APPROVED', 'REJECTED', 'WITHDRAWN', "
            "'VOIDED')",
            name="status",
        ),
        CheckConstraint(
            "confirmation_status IN ('NOT_REQUIRED', 'REQUIRED', 'CONFIRMED')",
            name="confirmation",
        ),
        CheckConstraint(
            "(kind = 'ORDINARY' AND amount_cents > 0) "
            "OR (kind = 'CORRECTION' AND amount_cents <> 0)",
            name="amount",
        ),
        CheckConstraint(
            "(entry_type = 'EXPENSE') = (split_mode IS NOT NULL)", name="split_presence"
        ),
        CheckConstraint(
            "(kind = 'CORRECTION') = (target_amount_cents IS NOT NULL) "
            "AND (kind = 'CORRECTION') = (base_effective_amount_cents IS NOT NULL) "
            "AND (kind = 'CORRECTION') = (basis_root_version IS NOT NULL) "
            "AND (kind = 'CORRECTION') = (basis_adjustment_version IS NOT NULL)",
            name="correction_fields",
        ),
        Index(
            "ix_records_ledger_id_occurred_at_id",
            "ledger_id",
            "occurred_at",
            "id",
        ),
        Index("ix_records_ledger_id_status", "ledger_id", "status"),
        Index("ix_records_root_record_id", "root_record_id"),
        Index(
            "uq_records_pending_correction",
            "root_record_id",
            unique=True,
            postgresql_where=text("kind = 'CORRECTION' AND status = 'PENDING_REVIEW'"),
        ),
        Index("ix_records_submitted_by_user_id", "submitted_by_user_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    ledger_id: Mapped[UUID] = mapped_column(ForeignKey("ledgers.id"))
    root_record_id: Mapped[UUID | None] = mapped_column(ForeignKey("records.id"))
    kind: Mapped[str] = mapped_column(String(16))
    entry_type: Mapped[str] = mapped_column(String(16))
    submitted_by_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    payer_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    category_code: Mapped[str] = mapped_column(String(32))
    occurred_at: Mapped[datetime]
    note: Mapped[str | None] = mapped_column(String(1000))
    correction_reason: Mapped[str | None] = mapped_column(String(500))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    target_amount_cents: Mapped[int | None] = mapped_column(BigInteger)
    base_effective_amount_cents: Mapped[int | None] = mapped_column(BigInteger)
    basis_root_version: Mapped[int | None] = mapped_column(BigInteger)
    basis_adjustment_version: Mapped[int | None] = mapped_column(BigInteger)
    split_mode: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24))
    version: Mapped[int] = mapped_column(BigInteger)
    content_version: Mapped[int] = mapped_column(BigInteger)
    confirmation_status: Mapped[str] = mapped_column(String(16))
    confirmed_content_version: Mapped[int | None] = mapped_column(BigInteger)
    confirmed_at: Mapped[datetime | None]
    confirmed_by_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    reviewed_at: Mapped[datetime | None]
    reviewed_by_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    review_reason: Mapped[str | None] = mapped_column(String(500))
    withdrawn_at: Mapped[datetime | None]
    voided_at: Mapped[datetime | None]
    voided_by_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    void_reason: Mapped[str | None] = mapped_column(String(500))
    adjustment_version: Mapped[int] = mapped_column(BigInteger)
    settlement_version: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class RecordContentVersion(Base):
    __tablename__ = "record_content_versions"

    record_id: Mapped[UUID] = mapped_column(ForeignKey("records.id"), primary_key=True)
    content_version: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    actor_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    change_kind: Mapped[str] = mapped_column(String(32))
    content: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime]


class SplitAllocation(Base):
    __tablename__ = "split_allocations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["record_id", "content_version"],
            [
                "record_content_versions.record_id",
                "record_content_versions.content_version",
            ],
        ),
        CheckConstraint(
            "weight_numerator >= 0 AND weight_denominator > 0", name="weight"
        ),
        CheckConstraint("amount_cents >= 0", name="amount"),
        CheckConstraint("rounding_increment_cents IN (0, 1)", name="rounding"),
    )

    record_id: Mapped[UUID] = mapped_column(primary_key=True)
    content_version: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    weight_numerator: Mapped[int] = mapped_column(BigInteger)
    weight_denominator: Mapped[int] = mapped_column(BigInteger)
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    rounding_increment_cents: Mapped[int] = mapped_column(BigInteger)


class RecordEvent(Base):
    __tablename__ = "record_events"
    __table_args__ = (
        Index("ix_record_events_record_id_created_at", "record_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    record_id: Mapped[UUID] = mapped_column(ForeignKey("records.id"))
    kind: Mapped[str] = mapped_column(String(32))
    actor_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    status_before: Mapped[str | None] = mapped_column(String(24))
    status_after: Mapped[str] = mapped_column(String(24))
    version: Mapped[int] = mapped_column(BigInteger)
    content_version: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(String(500))
    is_self_review: Mapped[bool]
    created_at: Mapped[datetime]
    request_id: Mapped[UUID | None]


class Budget(Base):
    __tablename__ = "budgets"
    __table_args__ = (
        CheckConstraint("limit_cents > 0", name="limit"),
        Index("ix_budgets_ledger_id_enabled", "ledger_id", "enabled"),
        Index("ix_budgets_ledger_id_category_code", "ledger_id", "category_code"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    ledger_id: Mapped[UUID] = mapped_column(ForeignKey("ledgers.id"))
    category_code: Mapped[str | None] = mapped_column(String(32))
    period_start: Mapped[datetime]
    period_end: Mapped[datetime]
    limit_cents: Mapped[int] = mapped_column(BigInteger)
    version: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool]
    created_by_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class BudgetThresholdEvent(Base):
    __tablename__ = "budget_threshold_events"
    __table_args__ = (
        UniqueConstraint("budget_id", "threshold"),
        CheckConstraint("threshold IN ('80', 'OVER')", name="threshold"),
        Index(
            "ix_budget_threshold_events_budget_id_triggered_at",
            "budget_id",
            "triggered_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    budget_id: Mapped[UUID] = mapped_column(ForeignKey("budgets.id"))
    threshold: Mapped[str] = mapped_column(String(8))
    usage_cents: Mapped[int] = mapped_column(BigInteger)
    limit_cents: Mapped[int] = mapped_column(BigInteger)
    triggered_at: Mapped[datetime]
    budget_version: Mapped[int | None] = mapped_column(BigInteger)
    request_id: Mapped[UUID | None]


class SettlementGeneration(Base):
    __tablename__ = "settlement_generations"
    __table_args__ = (
        UniqueConstraint("root_record_id", "generation_number"),
        Index("ix_settlement_generations_root_record_id", "root_record_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    ledger_id: Mapped[UUID] = mapped_column(ForeignKey("ledgers.id"))
    root_record_id: Mapped[UUID] = mapped_column(ForeignKey("records.id"))
    generation_number: Mapped[int] = mapped_column(BigInteger)
    actor_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    root_version: Mapped[int] = mapped_column(BigInteger)
    adjustment_version: Mapped[int] = mapped_column(BigInteger)
    settlement_version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime]
    request_id: Mapped[UUID | None]


class Settlement(Base):
    __tablename__ = "settlements"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING_PAYMENT', 'PENDING_RECEIPT', 'COMPLETED', 'CANCELLED')",
            name="status",
        ),
        CheckConstraint("amount_cents > 0", name="amount"),
        CheckConstraint("payer_user_id <> payee_user_id", name="distinct_parties"),
        CheckConstraint("payment_mark_round >= 0", name="round"),
        Index("ix_settlements_root_record_id_status", "root_record_id", "status"),
        Index("ix_settlements_payer_user_id", "payer_user_id"),
        Index("ix_settlements_payee_user_id", "payee_user_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    generation_id: Mapped[UUID] = mapped_column(ForeignKey("settlement_generations.id"))
    ledger_id: Mapped[UUID] = mapped_column(ForeignKey("ledgers.id"))
    root_record_id: Mapped[UUID] = mapped_column(ForeignKey("records.id"))
    payer_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    payee_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(24))
    version: Mapped[int] = mapped_column(BigInteger)
    payment_mark_round: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    paid_at: Mapped[datetime | None]
    confirmed_at: Mapped[datetime | None]
    cancelled_at: Mapped[datetime | None]


class SettlementRequest(Base):
    __tablename__ = "settlement_requests"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('CANCEL_SETTLEMENT', 'REVOKE_PAYMENT_MARK')", name="kind"
        ),
        CheckConstraint(
            "status IN ('PENDING', 'APPROVED', 'REJECTED', 'CLOSED')", name="status"
        ),
        Index(
            "uq_settlement_requests_pending",
            "settlement_id",
            "kind",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index("ix_settlement_requests_settlement_id", "settlement_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    settlement_id: Mapped[UUID] = mapped_column(ForeignKey("settlements.id"))
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    initiator_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    decider_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    target_payment_round: Mapped[int] = mapped_column(BigInteger)
    settlement_version: Mapped[int] = mapped_column(BigInteger)
    version: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime]
    decided_at: Mapped[datetime | None]
    decision_reason: Mapped[str | None] = mapped_column(String(500))
    closed_reason: Mapped[str | None] = mapped_column(String(32))


class SettlementEvent(Base):
    __tablename__ = "settlement_events"
    __table_args__ = (
        Index(
            "ix_settlement_events_settlement_id_created_at",
            "settlement_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    settlement_id: Mapped[UUID] = mapped_column(ForeignKey("settlements.id"))
    kind: Mapped[str] = mapped_column(String(32))
    actor_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    status_before: Mapped[str | None] = mapped_column(String(24))
    status_after: Mapped[str] = mapped_column(String(24))
    version: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime]
    request_id: Mapped[UUID | None]
    payment_mark_round: Mapped[int | None] = mapped_column(BigInteger)


class CreationReceipt(Base):
    __tablename__ = "creation_receipts"

    operation: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope: Mapped[str] = mapped_column(String(160), primary_key=True)
    submission_key: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSONB)
