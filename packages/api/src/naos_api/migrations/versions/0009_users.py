"""Users, their passwords, groups granting features, and the user behind an audit event.

Revision ID: 0009
Revises: 0008
"""

from alembic import op
from sqlmodel import Boolean, Column, Integer, PrimaryKeyConstraint, String, UniqueConstraint

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        Column("id", String(), nullable=False),
        Column("name", String(), nullable=False),
        Column("created_at", Integer(), nullable=False),
        Column("disabled_at", Integer(), nullable=True),
        PrimaryKeyConstraint("id"),
        UniqueConstraint("name"),
    )
    op.create_table(
        "user_passwords",
        Column("user_id", String(), nullable=False),
        Column("hash", String(), nullable=False),
        Column("must_change", Boolean(), nullable=False),
        Column("changed_at", Integer(), nullable=False),
        PrimaryKeyConstraint("user_id"),
    )
    op.create_table(
        "groups",
        Column("id", String(), nullable=False),
        Column("name", String(), nullable=False),
        Column("builtin", Boolean(), nullable=False),
        Column("created_at", Integer(), nullable=False),
        PrimaryKeyConstraint("id"),
        UniqueConstraint("name"),
    )
    op.create_table(
        "group_features",
        Column("group_id", String(), nullable=False),
        Column("feature", String(), nullable=False),
        PrimaryKeyConstraint("group_id", "feature"),
    )
    op.create_table(
        "group_members",
        Column("group_id", String(), nullable=False),
        Column("user_id", String(), nullable=False),
        PrimaryKeyConstraint("group_id", "user_id"),
    )
    op.create_index("ix_group_members_user_id", "group_members", ["user_id"])
    op.create_table(
        "audit_event_users",
        Column("event_id", String(), nullable=False),
        Column("user_id", String(), nullable=False),
        Column("user_name", String(), nullable=False),
        PrimaryKeyConstraint("event_id"),
    )
    op.create_index("ix_audit_event_users_user_id", "audit_event_users", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_audit_event_users_user_id", "audit_event_users")
    op.drop_table("audit_event_users")
    op.drop_index("ix_group_members_user_id", "group_members")
    op.drop_table("group_members")
    op.drop_table("group_features")
    op.drop_table("groups")
    op.drop_table("user_passwords")
    op.drop_table("users")
