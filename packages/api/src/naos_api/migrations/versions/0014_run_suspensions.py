"""The Runs an operator suspended: their VM is paused until they are resumed.

Revision ID: 0014
Revises: 0013
"""

from alembic import op
from sqlmodel import Column, Integer, String

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "run_suspensions",
        Column("run_id", String(), primary_key=True),
        Column("suspended_by", String(), nullable=False),
        Column("suspended_at", Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("run_suspensions")
