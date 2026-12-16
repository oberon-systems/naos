"""The browser every Run takes from its browser policy.

Revision ID: 0018
Revises: 0017
"""

from alembic import op
from sqlmodel import JSON, Column, Integer, String

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "run_browsers",
        Column("run_id", String(), primary_key=True),
        Column("policy_id", String(), nullable=False),
        Column("image_id", String(), nullable=False),
        Column("document", JSON(), nullable=False),
        Column("created_at", Integer(), nullable=False),
    )
    op.create_index("ix_run_browsers_policy_id", "run_browsers", ["policy_id"])
    op.create_index("ix_run_browsers_image_id", "run_browsers", ["image_id"])


def downgrade() -> None:
    op.drop_index("ix_run_browsers_image_id", table_name="run_browsers")
    op.drop_index("ix_run_browsers_policy_id", table_name="run_browsers")
    op.drop_table("run_browsers")
