"""Sandboxes: recipes, profiles, the branches runners keep, the sandbox of a Run, the a2a kind.

Revision ID: 0016
Revises: 0015
"""

from alembic import op
from sqlmodel import JSON, BigInteger, Column, Integer, String, UniqueConstraint

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # The one schema change in place, approved for the a2a policy kind; sqlite stores it as text.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TYPE policykind ADD VALUE IF NOT EXISTS 'A2A'")
    op.create_table(
        "sandbox_recipes",
        Column("digest", String(), primary_key=True),
        Column("script", String(), nullable=False),
        Column("created_at", Integer(), nullable=False),
    )
    op.create_table(
        "sandbox_profiles",
        Column("id", String(), primary_key=True),
        Column("name", String(), nullable=False),
        Column("spec", JSON(), nullable=False),
        Column("digest", String(), nullable=False),
        Column("created_at", Integer(), nullable=False),
        Column("updated_at", Integer(), nullable=False),
        UniqueConstraint("name"),
    )
    op.create_table(
        "sandbox_branches",
        Column("runner_id", String(), primary_key=True),
        Column("key", String(), primary_key=True),
        Column("profile_id", String(), nullable=True),
        Column("profile_name", String(), nullable=False),
        Column("image_id", String(), nullable=False),
        Column("image_digest", String(), nullable=False),
        Column("recipe_digest", String(), nullable=True),
        Column("status", String(), nullable=False),
        Column("size_bytes", BigInteger(), nullable=True),
        Column("exit_code", Integer(), nullable=True),
        Column("log_tail", String(), nullable=True),
        Column("built_at", Integer(), nullable=True),
        Column("used_at", Integer(), nullable=True),
        Column("created_at", Integer(), nullable=False),
        Column("updated_at", Integer(), nullable=False),
    )
    op.create_table(
        "run_sandboxes",
        Column("run_id", String(), primary_key=True),
        Column("policy_id", String(), nullable=False),
        Column("profile_id", String(), nullable=False),
        Column("image_id", String(), nullable=False),
        Column("branch_key", String(), nullable=False),
        Column("document", JSON(), nullable=False),
        Column("created_at", Integer(), nullable=False),
    )


# Postgres cannot drop an enum value: A2A stays in the type, and no row holds it any more.
def downgrade() -> None:
    op.drop_table("run_sandboxes")
    op.drop_table("sandbox_branches")
    op.drop_table("sandbox_profiles")
    op.drop_table("sandbox_recipes")
    op.execute("DELETE FROM run_policies WHERE kind = 'A2A'")
    op.execute("DELETE FROM policies WHERE kind = 'A2A'")
