"""The tools a registered MCP server listed when a runner last asked it.

Revision ID: 0007
Revises: 0006
"""

from alembic import op
from sqlmodel import JSON, Column, Integer, String

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "mcp_server_tools",
        Column("server", String(), primary_key=True),
        Column("tools", JSON(), nullable=False),
        Column("runner_id", String(), nullable=False),
        Column("listed_at", Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("mcp_server_tools")
