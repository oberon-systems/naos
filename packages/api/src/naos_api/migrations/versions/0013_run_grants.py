"""What an agent asked for while its Run worked, how an operator answered, and the grant window.

Revision ID: 0013
Revises: 0012
"""

from alembic import op
from sqlmodel import JSON, Column, Integer, String, UniqueConstraint

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "run_grants",
        Column("id", String(), primary_key=True),
        Column("run_id", String(), nullable=False),
        Column("seq", Integer(), nullable=False),
        Column("kind", String(), nullable=False),
        Column("target", JSON(), nullable=False),
        Column("reason", String(), nullable=False),
        Column("status", String(), nullable=False),
        Column("code", String(), nullable=True),
        Column("mode", String(), nullable=True),
        Column("expires_at", Integer(), nullable=True),
        Column("server", JSON(none_as_null=True), nullable=True),
        Column("decided_by", String(), nullable=True),
        Column("decided_at", Integer(), nullable=True),
        Column("created_at", Integer(), nullable=False),
        Column("updated_at", Integer(), nullable=False),
        UniqueConstraint("run_id", "seq"),
    )
    op.create_index("ix_run_grants_run_id", "run_grants", ["run_id"])
    op.create_table(
        "grant_settings",
        Column("id", Integer(), primary_key=True),
        Column("window_minutes", Integer(), nullable=False),
        Column("updated_by", String(), nullable=True),
        Column("updated_at", Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("grant_settings")
    op.drop_index("ix_run_grants_run_id", table_name="run_grants")
    op.drop_table("run_grants")
