"""The browser policy kind.

Revision ID: 0020
Revises: 0019
"""

from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # A schema change in place, approved for the browser policy kind; sqlite stores it as text.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TYPE policykind ADD VALUE IF NOT EXISTS 'BROWSER'")


# Postgres cannot drop an enum value: BROWSER stays in the type, and no row holds it any more.
def downgrade() -> None:
    op.execute("DELETE FROM run_policies WHERE kind = 'BROWSER'")
    op.execute("DELETE FROM policies WHERE kind = 'BROWSER'")
