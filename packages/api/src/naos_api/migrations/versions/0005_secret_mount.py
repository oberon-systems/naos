"""A secret can name the guest path its value is mounted at.

Revision ID: 0005
Revises: 0004
"""

from alembic import op
from sqlmodel import Column, String

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column("secrets", Column("mount", String(), nullable=True))


def downgrade() -> None:
    op.drop_column("secrets", "mount")
