"""Create the identity and ledger tables.

Revision ID: 0001
Revises: none
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "creation_receipts",
        sa.Column("operation", sa.String(length=32), nullable=False),
        sa.Column("scope", sa.String(length=64), nullable=False),
        sa.Column("submission_key", sa.Uuid(), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint(
            "operation", "scope", "submission_key", name=op.f("pk_creation_receipts")
        ),
    )
    op.create_table(
        "instance_control",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("instance_id", sa.Uuid(), nullable=False),
        sa.Column("business_epoch", sa.BigInteger(), nullable=False),
        sa.Column("auth_epoch", sa.BigInteger(), nullable=False),
        sa.Column("service_mode", sa.String(length=16), nullable=False),
        sa.CheckConstraint(
            "service_mode IN ('NORMAL', 'MAINTENANCE', 'BLOCKED')",
            name=op.f("ck_instance_control_service_mode"),
        ),
        sa.CheckConstraint(
            "business_epoch > 0 AND auth_epoch > 0",
            name=op.f("ck_instance_control_epochs"),
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_instance_control_singleton")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instance_control")),
        sa.UniqueConstraint(
            "instance_id", name=op.f("uq_instance_control_instance_id")
        ),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("username", sa.String(length=32), nullable=False),
        sa.Column("nickname", sa.String(length=32), nullable=False),
        sa.Column("phone", sa.String(length=21), nullable=True),
        sa.Column("password_hash", sa.String(length=256), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("platform_role", sa.String(length=16), nullable=False),
        sa.Column("profile_version", sa.BigInteger(), nullable=False),
        sa.Column("account_version", sa.BigInteger(), nullable=False),
        sa.Column("credential_version", sa.BigInteger(), nullable=False),
        sa.Column("session_epoch", sa.BigInteger(), nullable=False),
        sa.Column("security_version", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "platform_role IN ('USER', 'PLATFORM_ADMIN')", name=op.f("ck_users_role")
        ),
        sa.CheckConstraint(
            "status IN ('ENABLED', 'DISABLED')", name=op.f("ck_users_status")
        ),
        sa.CheckConstraint(
            "username ~ '^[a-z0-9_]{3,32}$'", name=op.f("ck_users_username")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("username", name=op.f("uq_users_username")),
    )
    op.create_table(
        "agreement_acceptances",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("user_agreement_version", sa.String(length=64), nullable=False),
        sa.Column("privacy_policy_version", sa.String(length=64), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_agreement_acceptances_user_id_users"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agreement_acceptances")),
    )
    op.create_index(
        op.f("ix_agreement_acceptances_user_id"),
        "agreement_acceptances",
        ["user_id"],
        unique=False,
    )
    op.create_table(
        "ledgers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('OPEN', 'CLOSED')", name=op.f("ck_ledgers_status")
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name=op.f("fk_ledgers_created_by_user_id_users"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledgers")),
    )
    op.create_table(
        "sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("credential_version", sa.BigInteger(), nullable=False),
        sa.Column("session_epoch", sa.BigInteger(), nullable=False),
        sa.Column("auth_epoch", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_active_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revocation_reason", sa.String(length=32), nullable=True),
        sa.CheckConstraint(
            "created_at <= last_active_at AND last_active_at <= idle_expires_at AND idle_expires_at <= absolute_expires_at",
            name=op.f("ck_sessions_time_order"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_sessions_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sessions")),
        sa.UniqueConstraint("token_digest", name=op.f("uq_sessions_token_digest")),
    )
    op.create_index(op.f("ix_sessions_user_id"), "sessions", ["user_id"], unique=False)
    op.create_table(
        "identity_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name=op.f("fk_identity_events_session_id_sessions"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_identity_events_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_identity_events")),
    )
    op.create_index(
        op.f("ix_identity_events_user_id"), "identity_events", ["user_id"], unique=False
    )
    op.create_table(
        "ledger_members",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ledger_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "role IN ('ADMIN', 'MEMBER')", name=op.f("ck_ledger_members_role")
        ),
        sa.CheckConstraint(
            "state IN ('ACTIVE', 'EXITED')", name=op.f("ck_ledger_members_state")
        ),
        sa.ForeignKeyConstraint(
            ["ledger_id"],
            ["ledgers.id"],
            name=op.f("fk_ledger_members_ledger_id_ledgers"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_ledger_members_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_members")),
        sa.UniqueConstraint(
            "ledger_id", "user_id", name=op.f("uq_ledger_members_ledger_id_user_id")
        ),
    )
    op.create_index(
        op.f("ix_ledger_members_user_id"), "ledger_members", ["user_id"], unique=False
    )
    op.create_table(
        "ledger_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ledger_id", sa.Uuid(), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("ledger_version", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["ledger_id", "actor_user_id"],
            ["ledger_members.ledger_id", "ledger_members.user_id"],
            name=op.f("fk_ledger_events_ledger_id_actor_user_id_ledger_members"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_events")),
    )
    op.create_index(
        "ix_ledger_events_ledger_id_created_at",
        "ledger_events",
        ["ledger_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "membership_episodes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("membership_id", sa.Uuid(), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("exited_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "exited_at IS NULL OR exited_at >= joined_at",
            name=op.f("ck_membership_episodes_time_order"),
        ),
        sa.ForeignKeyConstraint(
            ["membership_id"],
            ["ledger_members.id"],
            name=op.f("fk_membership_episodes_membership_id_ledger_members"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_membership_episodes")),
    )
    op.create_index(
        "uq_membership_episodes_open",
        "membership_episodes",
        ["membership_id"],
        unique=True,
        postgresql_where=sa.text("exited_at IS NULL"),
    )
    op.execute(
        "INSERT INTO instance_control "
        "(id, instance_id, business_epoch, auth_epoch, service_mode) "
        "VALUES (1, gen_random_uuid(), 1, 1, 'NORMAL')"
    )


def downgrade() -> None:
    op.drop_index(
        "uq_membership_episodes_open",
        table_name="membership_episodes",
        postgresql_where=sa.text("exited_at IS NULL"),
    )
    op.drop_table("membership_episodes")
    op.drop_index("ix_ledger_events_ledger_id_created_at", table_name="ledger_events")
    op.drop_table("ledger_events")
    op.drop_index(op.f("ix_ledger_members_user_id"), table_name="ledger_members")
    op.drop_table("ledger_members")
    op.drop_index(op.f("ix_identity_events_user_id"), table_name="identity_events")
    op.drop_table("identity_events")
    op.drop_index(op.f("ix_sessions_user_id"), table_name="sessions")
    op.drop_table("sessions")
    op.drop_table("ledgers")
    op.drop_index(
        op.f("ix_agreement_acceptances_user_id"), table_name="agreement_acceptances"
    )
    op.drop_table("agreement_acceptances")
    op.drop_table("users")
    op.drop_table("instance_control")
    op.drop_table("creation_receipts")
