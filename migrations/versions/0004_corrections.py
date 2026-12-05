"""Add correction basis columns and their check constraint.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_CONSTRAINT = (
    "(kind = 'CORRECTION') = (target_amount_cents IS NOT NULL) "
    "AND (kind = 'CORRECTION') = (base_effective_amount_cents IS NOT NULL) "
    "AND (kind = 'CORRECTION') = (basis_root_version IS NOT NULL) "
    "AND (kind = 'CORRECTION') = (basis_adjustment_version IS NOT NULL)"
)


def upgrade() -> None:
    op.add_column("records", sa.Column("target_amount_cents", sa.BigInteger()))
    op.add_column("records", sa.Column("base_effective_amount_cents", sa.BigInteger()))
    op.add_column("records", sa.Column("basis_root_version", sa.BigInteger()))
    op.add_column("records", sa.Column("basis_adjustment_version", sa.BigInteger()))
    op.create_check_constraint("ck_records_correction_fields", "records", _CONSTRAINT)
    op.create_index(
        "uq_records_pending_correction",
        "records",
        ["root_record_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'CORRECTION' AND status = 'PENDING_REVIEW'"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_records_pending_correction",
        table_name="records",
        postgresql_where=sa.text("kind = 'CORRECTION' AND status = 'PENDING_REVIEW'"),
    )
    op.drop_constraint("ck_records_correction_fields", "records", type_="check")
    op.drop_column("records", "basis_adjustment_version")
    op.drop_column("records", "basis_root_version")
    op.drop_column("records", "base_effective_amount_cents")
    op.drop_column("records", "target_amount_cents")
