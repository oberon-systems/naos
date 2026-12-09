"""Merges taken while a Run keeps going: one row per checkpoint, its diff, decision and report.

Revision ID: 0010
Revises: 0009
"""

from alembic import op
from sqlmodel import JSON, Column, Integer, PrimaryKeyConstraint, String

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "run_checkpoints",
        Column("run_id", String(), nullable=False),
        Column("seq", Integer(), nullable=False),
        Column("status", String(), nullable=False),
        Column("entries", JSON(), nullable=True),
        Column("decision", JSON(), nullable=True),
        Column("conflicts", JSON(), nullable=True),
        Column("report", JSON(), nullable=True),
        Column("reason", String(), nullable=True),
        Column("created_at", Integer(), nullable=False),
        Column("updated_at", Integer(), nullable=False),
        PrimaryKeyConstraint("run_id", "seq"),
    )


def downgrade() -> None:
    op.drop_table("run_checkpoints")
