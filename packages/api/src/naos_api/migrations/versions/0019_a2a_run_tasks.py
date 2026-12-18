"""The tasks the agent of one Run hands to the agent another Run serves.

Revision ID: 0019
Revises: 0018
"""

from alembic import op
from sqlmodel import JSON, Boolean, Column, Integer, String

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "a2a_run_tasks",
        Column("id", String(), primary_key=True),
        Column("run_id", String(), nullable=False),
        Column("serving_run_id", String(), nullable=False),
        Column("peer", String(), nullable=False),
        Column("served", String(), nullable=False),
        Column("state", String(), nullable=False),
        Column("text", String(), nullable=False),
        Column("data", JSON(none_as_null=True), nullable=True),
        Column("output", String(), nullable=True),
        Column("output_data", JSON(none_as_null=True), nullable=True),
        Column("error", String(), nullable=True),
        Column("cancel", Boolean(), nullable=False),
        Column("timeout_seconds", Integer(), nullable=False),
        Column("created_at", Integer(), nullable=False),
        Column("updated_at", Integer(), nullable=False),
        Column("ended_at", Integer(), nullable=True),
    )
    op.create_index("ix_a2a_run_tasks_run_id", "a2a_run_tasks", ["run_id"])
    op.create_index("ix_a2a_run_tasks_serving_run_id", "a2a_run_tasks", ["serving_run_id"])


def downgrade() -> None:
    op.drop_index("ix_a2a_run_tasks_serving_run_id", table_name="a2a_run_tasks")
    op.drop_index("ix_a2a_run_tasks_run_id", table_name="a2a_run_tasks")
    op.drop_table("a2a_run_tasks")
