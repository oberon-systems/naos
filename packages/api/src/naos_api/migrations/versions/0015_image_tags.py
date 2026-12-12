"""What each image is for: an agent image, a sandbox image, or both.

Revision ID: 0015
Revises: 0014
"""

from alembic import op
from sqlmodel import Column, Integer, String

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "image_tags",
        Column("image_id", String(), primary_key=True),
        Column("tag", String(), primary_key=True),
        Column("created_at", Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("image_tags")
