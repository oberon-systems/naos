"""Whether a runner lets naos-cli attach to its consoles itself, and the one-time tickets for it.

Revision ID: 0012
Revises: 0011
"""

from alembic import op
from sqlmodel import Boolean, Column, Integer, String

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "runner_direct_consoles",
        Column("runner_id", String(), primary_key=True),
        Column("enabled", Boolean(), nullable=False),
        Column("address", String(), nullable=False),
        Column("port", Integer(), nullable=False),
        Column("fingerprint", String(), nullable=True),
        Column("updated_at", Integer(), nullable=False),
    )
    op.create_table(
        "console_tickets",
        Column("digest", String(), primary_key=True),
        Column("run_id", String(), nullable=False),
        Column("runner_id", String(), nullable=False),
        Column("user_id", String(), nullable=False),
        Column("user_name", String(), nullable=False),
        Column("credential", String(), nullable=False),
        Column("expires_at", Integer(), nullable=False),
        Column("redeemed_at", Integer(), nullable=True),
    )
    op.create_index("ix_console_tickets_run_id", "console_tickets", ["run_id"])


def downgrade() -> None:
    op.drop_index("ix_console_tickets_run_id", table_name="console_tickets")
    op.drop_table("console_tickets")
    op.drop_table("runner_direct_consoles")
