"""The agents an image carries, as its build manifest states them.

Revision ID: 0006
Revises: 0005
"""

from alembic import op
from sqlmodel import JSON, Column, Integer, PrimaryKeyConstraint, String

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "image_harnesses",
        Column("image_id", String(), nullable=False),
        Column("name", String(), nullable=False),
        Column("spec", JSON(), nullable=False),
        Column("created_at", Integer(), nullable=False),
        PrimaryKeyConstraint("image_id", "name"),
    )


def downgrade() -> None:
    op.drop_table("image_harnesses")
