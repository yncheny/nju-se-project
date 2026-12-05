"""Create record, content-version, split and event tables.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "records",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ledger_id", sa.Uuid(), nullable=False),
        sa.Column("root_record_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("entry_type", sa.String(length=16), nullable=False),
        sa.Column("submitted_by_user_id", sa.Uuid(), nullable=False),
        sa.Column("payer_user_id", sa.Uuid(), nullable=True),
        sa.Column("category_code", sa.String(length=32), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.String(length=1000), nullable=True),
        sa.Column("correction_reason", sa.String(length=500), nullable=True),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("split_mode", sa.String(length=16), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("content_version", sa.BigInteger(), nullable=False),
        sa.Column("confirmation_status", sa.String(length=16), nullable=False),
        sa.Column("confirmed_content_version", sa.BigInteger(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("review_reason", sa.String(length=500), nullable=True),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("voided_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("void_reason", sa.String(length=500), nullable=True),
        sa.Column("adjustment_version", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(entry_type = 'EXPENSE') = (split_mode IS NOT NULL)",
            name=op.f("ck_records_split_presence"),
        ),
        sa.CheckConstraint(
            "(kind = 'ORDINARY' AND amount_cents > 0) OR (kind = 'CORRECTION' AND amount_cents <> 0)",
            name=op.f("ck_records_amount"),
        ),
        sa.CheckConstraint(
            "confirmation_status IN ('NOT_REQUIRED', 'REQUIRED', 'CONFIRMED')",
            name=op.f("ck_records_confirmation"),
        ),
        sa.CheckConstraint(
            "entry_type IN ('EXPENSE', 'INCOME')", name=op.f("ck_records_entry_type")
        ),
        sa.CheckConstraint(
            "kind IN ('ORDINARY', 'CORRECTION')", name=op.f("ck_records_kind")
        ),
        sa.CheckConstraint(
            "status IN ('PENDING_REVIEW', 'APPROVED', 'REJECTED', 'WITHDRAWN', 'VOIDED')",
            name=op.f("ck_records_status"),
        ),
        sa.ForeignKeyConstraint(
            ["confirmed_by_user_id"],
            ["users.id"],
            name=op.f("fk_records_confirmed_by_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["ledger_id"], ["ledgers.id"], name=op.f("fk_records_ledger_id_ledgers")
        ),
        sa.ForeignKeyConstraint(
            ["payer_user_id"], ["users.id"], name=op.f("fk_records_payer_user_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by_user_id"],
            ["users.id"],
            name=op.f("fk_records_reviewed_by_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["root_record_id"],
            ["records.id"],
            name=op.f("fk_records_root_record_id_records"),
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by_user_id"],
            ["users.id"],
            name=op.f("fk_records_submitted_by_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["voided_by_user_id"],
            ["users.id"],
            name=op.f("fk_records_voided_by_user_id_users"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_records")),
    )
    op.create_index(
        "ix_records_ledger_id_occurred_at_id",
        "records",
        ["ledger_id", "occurred_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_records_ledger_id_status", "records", ["ledger_id", "status"], unique=False
    )
    op.create_index(
        "ix_records_root_record_id", "records", ["root_record_id"], unique=False
    )
    op.create_index(
        "ix_records_submitted_by_user_id",
        "records",
        ["submitted_by_user_id"],
        unique=False,
    )
    op.create_table(
        "record_content_versions",
        sa.Column("record_id", sa.Uuid(), nullable=False),
        sa.Column("content_version", sa.BigInteger(), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=False),
        sa.Column("change_kind", sa.String(length=32), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name=op.f("fk_record_content_versions_actor_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["record_id"],
            ["records.id"],
            name=op.f("fk_record_content_versions_record_id_records"),
        ),
        sa.PrimaryKeyConstraint(
            "record_id", "content_version", name=op.f("pk_record_content_versions")
        ),
    )
    op.create_table(
        "record_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("record_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=False),
        sa.Column("status_before", sa.String(length=24), nullable=True),
        sa.Column("status_after", sa.String(length=24), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("content_version", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("is_self_review", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name=op.f("fk_record_events_actor_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["record_id"],
            ["records.id"],
            name=op.f("fk_record_events_record_id_records"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_record_events")),
    )
    op.create_index(
        "ix_record_events_record_id_created_at",
        "record_events",
        ["record_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "split_allocations",
        sa.Column("record_id", sa.Uuid(), nullable=False),
        sa.Column("content_version", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("weight_numerator", sa.BigInteger(), nullable=False),
        sa.Column("weight_denominator", sa.BigInteger(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("rounding_increment_cents", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "amount_cents >= 0", name=op.f("ck_split_allocations_amount")
        ),
        sa.CheckConstraint(
            "rounding_increment_cents IN (0, 1)",
            name=op.f("ck_split_allocations_rounding"),
        ),
        sa.CheckConstraint(
            "weight_numerator >= 0 AND weight_denominator > 0",
            name=op.f("ck_split_allocations_weight"),
        ),
        sa.ForeignKeyConstraint(
            ["record_id", "content_version"],
            [
                "record_content_versions.record_id",
                "record_content_versions.content_version",
            ],
            name=op.f(
                "fk_split_allocations_record_id_content_version_record_content_versions"
            ),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_split_allocations_user_id_users")
        ),
        sa.PrimaryKeyConstraint(
            "record_id", "content_version", "user_id", name=op.f("pk_split_allocations")
        ),
    )


def downgrade() -> None:
    op.drop_table("split_allocations")
    op.drop_index("ix_record_events_record_id_created_at", table_name="record_events")
    op.drop_table("record_events")
    op.drop_table("record_content_versions")
    op.drop_index("ix_records_submitted_by_user_id", table_name="records")
    op.drop_index("ix_records_root_record_id", table_name="records")
    op.drop_index("ix_records_ledger_id_status", table_name="records")
    op.drop_index("ix_records_ledger_id_occurred_at_id", table_name="records")
    op.drop_table("records")
