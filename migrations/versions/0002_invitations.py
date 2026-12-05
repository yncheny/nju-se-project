"""Create invitation and invitation-event tables.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The invitation scope names both the ledger and the operator.
    op.alter_column(
        "creation_receipts",
        "scope",
        type_=sa.String(length=160),
        existing_type=sa.String(length=64),
    )
    op.create_table(
        "invitations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ledger_id", sa.Uuid(), nullable=False),
        sa.Column("inviter_user_id", sa.Uuid(), nullable=False),
        sa.Column("invitee_user_id", sa.Uuid(), nullable=False),
        sa.Column("inviter_nickname_snapshot", sa.String(length=32), nullable=False),
        sa.Column("invitee_nickname_snapshot", sa.String(length=32), nullable=False),
        sa.Column("ledger_name_snapshot", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidated_reason", sa.String(length=32), nullable=True),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("confirmed_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("joined_membership_id", sa.Uuid(), nullable=True),
        sa.Column("joined_episode_id", sa.Uuid(), nullable=True),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(status = 'COMPLETED') = (completed_at IS NOT NULL)",
            name=op.f("ck_invitations_completion"),
        ),
        sa.CheckConstraint(
            "(status = 'INVALIDATED') = (invalidated_at IS NOT NULL)",
            name=op.f("ck_invitations_invalidation"),
        ),
        sa.CheckConstraint(
            "status <> 'INVALIDATED' OR invalidated_reason IS NOT NULL",
            name=op.f("ck_invitations_invalidation_reason"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING_ACCEPTANCE', 'PENDING_CONFIRMATION', 'COMPLETED', 'INVALIDATED')",
            name=op.f("ck_invitations_status"),
        ),
        sa.ForeignKeyConstraint(
            ["confirmed_by_user_id"],
            ["users.id"],
            name=op.f("fk_invitations_confirmed_by_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["invitee_user_id"],
            ["users.id"],
            name=op.f("fk_invitations_invitee_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["inviter_user_id"],
            ["users.id"],
            name=op.f("fk_invitations_inviter_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["joined_episode_id"],
            ["membership_episodes.id"],
            name=op.f("fk_invitations_joined_episode_id_membership_episodes"),
        ),
        sa.ForeignKeyConstraint(
            ["joined_membership_id"],
            ["ledger_members.id"],
            name=op.f("fk_invitations_joined_membership_id_ledger_members"),
        ),
        sa.ForeignKeyConstraint(
            ["ledger_id"], ["ledgers.id"], name=op.f("fk_invitations_ledger_id_ledgers")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invitations")),
    )
    op.create_index(
        "ix_invitations_invitee_user_id_created_at",
        "invitations",
        ["invitee_user_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_invitations_unfinished",
        "invitations",
        ["ledger_id", "invitee_user_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('PENDING_ACCEPTANCE', 'PENDING_CONFIRMATION')"
        ),
    )
    op.create_table(
        "invitation_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("invitation_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name=op.f("fk_invitation_events_actor_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["invitation_id"],
            ["invitations.id"],
            name=op.f("fk_invitation_events_invitation_id_invitations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invitation_events")),
    )
    op.create_index(
        "ix_invitation_events_invitation_id_created_at",
        "invitation_events",
        ["invitation_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.alter_column(
        "creation_receipts",
        "scope",
        type_=sa.String(length=64),
        existing_type=sa.String(length=160),
    )
    op.drop_index(
        "ix_invitation_events_invitation_id_created_at", table_name="invitation_events"
    )
    op.drop_table("invitation_events")
    op.drop_index(
        "uq_invitations_unfinished",
        table_name="invitations",
        postgresql_where=sa.text(
            "status IN ('PENDING_ACCEPTANCE', 'PENDING_CONFIRMATION')"
        ),
    )
    op.drop_index("ix_invitations_invitee_user_id_created_at", table_name="invitations")
    op.drop_table("invitations")
