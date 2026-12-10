"""The images whose build manifest says their guest can freeze its workspace for a checkpoint.

Revision ID: 0011
Revises: 0010
"""

from alembic import op
from sqlmodel import Column, Integer, String

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "image_checkpoints",
        Column("image_id", String(), primary_key=True),
        Column("created_at", Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("image_checkpoints")
