import re
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlmodel import Enum, SQLModel, inspect, text

from naos_api import schema
from naos_api.app import create_app
from naos_api.cli import main
from naos_api.db import Database
from naos_api.schema import Engine
from naos_api.settings import Settings

Configure = Callable[..., Settings]

PROBE_REVISION = """
from alembic import op
from sqlmodel import Column, Integer

revision = "ffe0"
down_revision = "{head}"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("images", Column("probe", Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("images", "probe")
"""


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    db = Database(settings.database_url)
    yield db.engine
    db.engine.dispose()


def revision_of(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return schema.current(connection)


def upgrade_to(engine: Engine, revision: str) -> None:
    with engine.begin() as connection:
        command.upgrade(schema.config(connection), revision)


def test_every_revision_goes_up_and_back_down(engine: Engine) -> None:
    script = ScriptDirectory.from_config(schema.config(None))
    revisions = [r.revision for r in reversed(list(script.walk_revisions()))]
    for revision in revisions:
        upgrade_to(engine, revision)
        assert revision_of(engine) == revision

    for expected in reversed([None, *revisions[:-1]]):
        assert schema.downgrade(engine) == expected
    assert set(inspect(engine).get_table_names()) <= {schema.VERSION_TABLE}
    assert schema.migrate(engine) == schema.head()


def test_head_matches_the_models(engine: Engine) -> None:
    schema.migrate(engine)
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        diff = compare_metadata(context, SQLModel.metadata)
    assert diff == [], f"the migrations do not build the models: {diff}"


def test_postgres_enums_hold_every_value_of_the_models() -> None:
    script = ScriptDirectory.from_config(schema.config(None))
    built: dict[str, set[str]] = {}
    for revision in script.walk_revisions():
        for value in vars(revision.module).values():
            if isinstance(value, Enum):
                built.setdefault(str(value.name), set()).update(value.enums)
        source = Path(revision.path).read_text()
        for name, added in re.findall(r"ALTER TYPE (\w+) ADD VALUE IF NOT EXISTS '(\w+)'", source):
            built.setdefault(name, set()).add(added)

    columns = [column for table in SQLModel.metadata.tables.values() for column in table.columns]
    wanted = {str(c.type.name): set(c.type.enums) for c in columns if isinstance(c.type, Enum)}
    assert built == wanted


def test_an_empty_database_comes_up_at_head(settings: Settings) -> None:
    app = create_app()
    assert revision_of(app.state.db.engine) == schema.head()


def test_an_empty_database_is_refused_without_auto_migrate(
    settings: Settings, configure: Configure
) -> None:
    configure(database_auto_migrate=False)
    with pytest.raises(schema.SchemaError, match="the database is empty"):
        create_app()


def test_a_database_behind_head_is_refused_until_migrate(
    settings: Settings, engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrations = tmp_path / "migrations"
    shutil.copytree(schema.MIGRATIONS, migrations, ignore=shutil.ignore_patterns("__pycache__"))
    head = schema.head()
    (migrations / "versions" / "ffe0_probe.py").write_text(PROBE_REVISION.format(head=head))
    upgrade_to(engine, head)
    monkeypatch.setattr(schema, "MIGRATIONS", migrations)

    with pytest.raises(schema.SchemaError, match=f"at revision {head}, behind head ffe0"):
        create_app()
    assert main(["migrate"]) == 0
    assert revision_of(create_app().state.db.engine) == "ffe0"


def test_an_unknown_revision_is_refused(settings: Settings, engine: Engine) -> None:
    schema.migrate(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE alembic_version SET version_num = 'ffff'")

    with pytest.raises(schema.SchemaError, match="revision ffff, unknown to this api"):
        create_app()
    assert main(["migrate"]) == 1
    assert main(["downgrade"]) == 1


def test_an_unversioned_database_is_refused_then_stamped(
    settings: Settings, engine: Engine
) -> None:
    upgrade_to(engine, schema.FIRST)
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE alembic_version")

    with pytest.raises(schema.SchemaError, match="tables but no revision"):
        create_app()
    assert main(["migrate"]) == 0
    assert revision_of(create_app().state.db.engine) == schema.head()


def test_an_unversioned_database_that_differs_is_not_stamped(
    settings: Settings, engine: Engine
) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE leases (id VARCHAR(64) PRIMARY KEY)")

    with pytest.raises(schema.SchemaError, match=r"\bleases\b.* differ from revision 0001"):
        schema.migrate(engine)
    assert revision_of(engine) is None


def test_downgrade_needs_a_revision(settings: Settings) -> None:
    assert main(["downgrade"]) == 1


def test_stored_secrets_are_not_mounted_after_the_upgrade(engine: Engine) -> None:
    row = "INSERT INTO secrets (id, name, created_at, value) VALUES ('sec_1', 'alpha', 1, 'v1.x.y')"
    upgrade_to(engine, "0004")
    with engine.begin() as connection:
        connection.execute(text(row))

    upgrade_to(engine, "0005")

    with engine.connect() as connection:
        stored = connection.execute(text("SELECT id, value, mount FROM secrets")).all()
    assert [tuple(found) for found in stored] == [("sec_1", "v1.x.y", None)]
    assert schema.downgrade(engine) == "0004"
    with engine.connect() as connection:
        kept = connection.execute(text("SELECT id, value FROM secrets")).all()
    assert [tuple(found) for found in kept] == [("sec_1", "v1.x.y")]
    assert "mount" not in {column["name"] for column in inspect(engine).get_columns("secrets")}


def test_the_a2a_document_of_a_sandboxed_run_moves_to_run_a2a(engine: Engine) -> None:
    document = '{"a2a": {"peers": [{"name": "sandbox", "sandbox": "alpha"}]}, "sandbox": {}}'
    row = text(
        "INSERT INTO run_sandboxes (run_id, policy_id, profile_id, image_id, branch_key, "
        "document, created_at) VALUES ('run_1', 'a2apol_1', 'sbx_1', 'img_1', 'k', :document, 7)"
    )
    upgrade_to(engine, "0016")
    with engine.begin() as connection:
        connection.execute(row, {"document": document})

    upgrade_to(engine, "0017")

    with engine.connect() as connection:
        moved = connection.execute(text("SELECT run_id, policy_id, document FROM run_a2a")).all()
    assert [tuple(found)[:2] for found in moved] == [("run_1", "a2apol_1")]
    assert "sandbox" in str(moved[0][2]) and '"a2a"' not in str(moved[0][2])
