"""Remote A2A agents, their fetched cards, and the a2a document of every Run.

Revision ID: 0017
Revises: 0016
"""

from alembic import op
from sqlmodel import JSON, Column, Integer, MetaData, String, Table, UniqueConstraint, select

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "a2a_agents",
        Column("id", String(), primary_key=True),
        Column("name", String(), nullable=False),
        Column("card_url", String(), nullable=False),
        Column("credential", String(), nullable=True),
        Column("auth", String(), nullable=False),
        Column("header", String(), nullable=True),
        Column("timeout_seconds", Integer(), nullable=False),
        Column("max_calls_per_minute", Integer(), nullable=False),
        Column("max_input_bytes", Integer(), nullable=False),
        Column("card_digest", String(), nullable=True),
        Column("interface_url", String(), nullable=True),
        Column("pinned_at", Integer(), nullable=True),
        Column("disabled_at", Integer(), nullable=True),
        Column("created_at", Integer(), nullable=False),
        Column("updated_at", Integer(), nullable=False),
        UniqueConstraint("name"),
    )
    op.create_table(
        "a2a_agent_cards",
        Column("agent", String(), primary_key=True),
        Column("card", JSON(), nullable=False),
        Column("digest", String(), nullable=False),
        Column("interface_url", String(), nullable=True),
        Column("problem", String(), nullable=True),
        Column("runner_id", String(), nullable=False),
        Column("fetched_at", Integer(), nullable=False),
    )
    run_a2a = op.create_table(
        "run_a2a",
        Column("run_id", String(), primary_key=True),
        Column("policy_id", String(), nullable=True),
        Column("document", JSON(), nullable=False),
        Column("created_at", Integer(), nullable=False),
    )
    # Until now a Run's a2a document lived beside its sandbox; a Run made then has one row there.
    bind = op.get_bind()
    sandboxes = Table("run_sandboxes", MetaData(), autoload_with=bind)
    rows = bind.execute(
        select(
            sandboxes.c.run_id,
            sandboxes.c.policy_id,
            sandboxes.c.document,
            sandboxes.c.created_at,
        )
    ).all()
    if rows:
        op.bulk_insert(
            run_a2a,
            [
                {
                    "run_id": row.run_id,
                    "policy_id": row.policy_id,
                    "document": row.document["a2a"],
                    "created_at": row.created_at,
                }
                for row in rows
            ],
        )


def downgrade() -> None:
    op.drop_table("run_a2a")
    op.drop_table("a2a_agent_cards")
    op.drop_table("a2a_agents")
