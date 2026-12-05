"""Record correlation IDs and facts needed by the ledger history projection.

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_EVENT_TABLES = (
    "invitation_events",
    "ledger_events",
    "record_events",
    "budget_threshold_events",
    "settlement_generations",
    "settlement_events",
)


def upgrade() -> None:
    for table in _EVENT_TABLES:
        op.add_column(table, sa.Column("request_id", sa.Uuid(), nullable=True))
    op.add_column(
        "budget_threshold_events", sa.Column("budget_version", sa.BigInteger())
    )
    op.add_column("settlement_events", sa.Column("payment_mark_round", sa.BigInteger()))


def downgrade() -> None:
    op.drop_column("settlement_events", "payment_mark_round")
    op.drop_column("budget_threshold_events", "budget_version")
    for table in reversed(_EVENT_TABLES):
        op.drop_column(table, "request_id")
