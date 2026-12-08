"""The console tty an image's build manifest states.

Revision ID: 0008
Revises: 0007
"""

from alembic import op
from sqlmodel import Column, Integer, String

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "image_consoles",
        Column("image_id", String(), primary_key=True),
        Column("console", String(), nullable=False),
        Column("created_at", Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("image_consoles")
