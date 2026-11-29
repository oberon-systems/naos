"""Secret values are encrypted in place; the table keeps its shape.

Revision ID: 0004
Revises: 0003
"""

from collections.abc import Callable

from alembic import op
from sqlmodel import text

from naos_api.errors import SecretKeyError
from naos_api.schema import SchemaError
from naos_api.sealing import UnsealError, keyring

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | None = None
depends_on: str | None = None

READ = text("SELECT id, value FROM secrets")
WRITE = text("UPDATE secrets SET value = :value WHERE id = :id")


# Every revision of one run shares a transaction, so a value that fails changes nothing.
def _rewrite(change: Callable[[str, str], str]) -> None:
    connection = op.get_bind()
    for owner, value in connection.execute(READ).all():
        try:
            changed = change(owner, value)
        except (SecretKeyError, UnsealError) as err:
            raise SchemaError(f"secret {owner}: {err}") from None
        connection.execute(WRITE, {"id": owner, "value": changed})


def upgrade() -> None:
    _rewrite(keyring().seal)


def downgrade() -> None:
    _rewrite(keyring().open)
