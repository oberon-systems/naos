import logging
from collections.abc import Callable
from typing import Any

import pytest
from alembic import command
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlmodel import Session, select, text

from naos_api import schema
from naos_api.cli import main
from naos_api.db import Database
from naos_api.errors import SecretKeyError
from naos_api.models import AuditEvent, Secret
from naos_api.sealing import Keyring, UnsealError, keyring
from naos_api.secrets import create_secret, issue_credentials, rotate_secret
from naos_api.settings import Settings

Configure = Callable[..., Settings]

FIRST, SECOND = "1" * 64, "2" * 64
VALUE = "secret-alpha-value"
BEFORE_SEALING = "0003"
SEALING = "0004"


def _use(configure: Configure, kid: str | None, keys: Any = ...) -> None:
    values: dict[str, Any] = {"secret_kid": kid}
    configure(**values if keys is ... else values | {"secret_keys": keys})


def _stored(session: Session, name: str = "alpha") -> str:
    row = session.connection().execute(
        text("SELECT value FROM secrets WHERE name = :name"), {"name": name}
    )
    return str(row.scalar_one())


def _write(session: Session, value: str, name: str = "alpha") -> None:
    session.connection().execute(
        text("UPDATE secrets SET value = :value WHERE name = :name"), {"value": value, "name": name}
    )
    session.commit()
    session.expire_all()


def test_a_sealed_value_opens_and_never_repeats() -> None:
    ring = Keyring({"k1": FIRST}, "k1")
    sealed = [ring.seal("sec_a", VALUE) for _ in range(2)]

    assert sealed[0] != sealed[1]
    assert all(text.startswith("v1.k1.") and VALUE not in text for text in sealed)
    assert [ring.open("sec_a", text) for text in sealed] == [VALUE, VALUE]


def test_every_accepted_value_survives() -> None:
    ring = Keyring({"k1": FIRST}, "k1")
    for value in ("a", "x" * 8192, '{\n\t"key": "a=="\r\n}', "v1.k1.AAAA"):
        assert ring.open("sec_a", ring.seal("sec_a", value)) == value


def test_an_older_key_opens_what_it_sealed() -> None:
    sealed = Keyring({"k1": FIRST}, "k1").seal("sec_a", VALUE)
    both = Keyring({"k1": FIRST, "k2": SECOND}, "k2")

    assert both.open("sec_a", sealed) == VALUE
    assert both.seal("sec_a", VALUE).startswith("v1.k2.")


def _damaged(sealed: str) -> str:
    head, body = sealed.rsplit(".", 1)
    return f"{head}.{'B' if body[0] == 'A' else 'A'}{body[1:]}"


@pytest.mark.parametrize(
    ("keys", "owner", "change"),
    [
        ({"k1": FIRST}, "sec_b", lambda sealed: sealed),
        ({"k1": SECOND}, "sec_a", lambda sealed: sealed),
        ({"k2": FIRST}, "sec_a", lambda sealed: sealed),
        ({}, "sec_a", lambda sealed: sealed),
        ({"k1": FIRST, "k2": FIRST}, "sec_a", lambda sealed: sealed.replace(".k1.", ".k2.")),
        ({"k1": FIRST}, "sec_a", _damaged),
        ({"k1": FIRST}, "sec_a", lambda sealed: sealed[:-4]),
        ({"k1": FIRST}, "sec_a", lambda sealed: sealed.replace("v1.", "v2.", 1)),
        ({"k1": FIRST}, "sec_a", lambda sealed: VALUE),
        ({"k1": FIRST}, "sec_a", lambda sealed: ""),
    ],
)
def test_what_is_not_sealed_for_this_row_does_not_open(
    keys: dict[str, str], owner: str, change: Callable[[str], str]
) -> None:
    sealed = Keyring({"k1": FIRST}, "k1").seal("sec_a", VALUE)

    with pytest.raises(UnsealError) as failed:
        Keyring(keys, None).open(owner, change(sealed))
    assert VALUE not in str(failed.value)


@pytest.mark.parametrize(
    "ring", [Keyring({}, None), Keyring({"k1": FIRST}, None), Keyring({}, "k1")]
)
def test_nothing_is_sealed_without_the_named_key(ring: Keyring) -> None:
    with pytest.raises(SecretKeyError):
        ring.seal("sec_a", VALUE)


def test_a_keyring_does_not_print_its_keys() -> None:
    assert FIRST not in repr(Keyring({"k1": FIRST}, "k1"))


def test_a_malformed_key_is_refused_without_being_printed(configure: Configure) -> None:
    malformed = "not-a-key-" + "a" * 20
    for name in ("secret_keys", "master_keys"):
        with pytest.raises(ValidationError) as failed:
            configure(database_url="sqlite://", **{name: {"k1": malformed}})
        assert malformed not in str(failed.value)
        with pytest.raises(ValidationError):
            configure(**{name: {"k1": malformed}})
        configure(database_url="sqlite://", **{name: None})


def test_the_database_never_holds_the_value(session: Session) -> None:
    secret = create_secret(session, "alpha", VALUE, None)
    created = _stored(session)
    rotate_secret(session, "alpha", "secret-beta-value", 100)
    rotated = _stored(session)

    assert created.startswith("v1.") and VALUE not in created
    assert rotated.startswith("v1.") and "secret-beta-value" not in rotated
    assert keyring().open(secret.id, rotated) == "secret-beta-value"
    assert issue_credentials(session, {"alpha"}, 100, 60)["alpha"].value == "secret-beta-value"


def test_rotating_moves_a_value_to_the_current_key(session: Session, configure: Configure) -> None:
    _use(configure, "k1", {"k1": FIRST})
    create_secret(session, "alpha", VALUE, None)
    _use(configure, "k2", {"k1": FIRST, "k2": SECOND})

    assert issue_credentials(session, {"alpha"}, 100, 60)["alpha"].value == VALUE
    rotate_secret(session, "alpha", VALUE, 100)
    _use(configure, "k2", {"k2": SECOND})
    assert issue_credentials(session, {"alpha"}, 100, 60)["alpha"].value == VALUE


def test_the_model_refuses_to_store_plain_text(session: Session) -> None:
    for value in (VALUE, "", "v1.k1.short"):
        session.add(Secret(id="sec_a", name="alpha", value=value))
        with pytest.raises(Exception, match="must be sealed") as failed:
            session.commit()
        session.rollback()
        assert VALUE not in str(failed.value)
    assert session.exec(select(Secret)).all() == []


def test_a_value_that_does_not_open_is_not_issued_and_stops_nothing_else(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("alpha", "beta", "gamma"):
        create_secret(session, name, f"value-{name}", None)
    _write(session, "value-in-plain-text")
    _write(session, _stored(session, "gamma"), "beta")

    with caplog.at_level(logging.ERROR):
        issued = issue_credentials(session, {"alpha", "beta", "gamma"}, 100, 60)

    assert {name: value.value for name, value in issued.items()} == {"gamma": "value-gamma"}
    assert "alpha" in caplog.text and "beta" in caplog.text
    assert "value-" not in caplog.text


def test_no_secret_is_stored_without_a_key(
    client: TestClient, session: Session, configure: Configure
) -> None:
    body = {"name": "alpha", "value": VALUE}
    _use(configure, None)
    refused = client.post("/api/v1/secrets", json=body)
    assert refused.status_code == 503 and VALUE not in refused.text
    assert client.get("/api/v1/secrets").json() == []
    assert session.exec(select(AuditEvent).where(AuditEvent.event == "secret_created")).all() == []

    _use(configure, "k1")
    assert client.post("/api/v1/secrets", json=body).status_code == 201
    before = _stored(session)
    _use(configure, "gone")
    assert client.post("/api/v1/secrets/alpha/rotate", json={"value": "b"}).status_code == 503
    session.expire_all()
    assert _stored(session) == before
    # What needs no value still works, so an operator can clean up.
    assert client.get("/api/v1/secrets/alpha").status_code == 200
    assert client.delete("/api/v1/secrets/alpha").status_code == 204


@pytest.fixture
def plain(settings: Settings) -> Any:
    """A database of the release before: two secrets in plain text."""
    db = Database(settings.database_url)
    with db.engine.begin() as connection:
        command.upgrade(schema.config(connection), BEFORE_SEALING)
        for name in ("alpha", "beta"):
            connection.execute(
                text(
                    "INSERT INTO secrets (id, name, value, created_at)"
                    " VALUES (:id, :name, :value, 1)"
                ),
                {"id": f"sec_{name}", "name": name, "value": f"value-{name}"},
            )
    yield db
    db.engine.dispose()


def _rows(db: Database) -> dict[str, str]:
    with db.engine.connect() as connection:
        rows = connection.execute(text("SELECT name, value FROM secrets")).all()
    return {row.name: row.value for row in rows}


def _back_to_sealing(db: Database) -> None:
    """Undoes what came after the sealing, which must leave every value as it is."""
    sealed = _rows(db)
    while schema.downgrade(db.engine) != SEALING:
        pass
    assert _rows(db) == sealed


def test_the_migration_seals_every_stored_value_and_the_downgrade_opens_it(plain: Database) -> None:
    assert main(["migrate"]) == 0
    sealed = _rows(plain)
    assert set(sealed) == {"alpha", "beta"}
    assert all(value.startswith("v1.k1.") and "value-" not in value for value in sealed.values())
    with Session(plain.engine) as session:
        issued = issue_credentials(session, {"alpha", "beta"}, 100, 60)
    assert {n: c.value for n, c in issued.items()} == {"alpha": "value-alpha", "beta": "value-beta"}

    _back_to_sealing(plain)
    assert main(["downgrade"]) == 0
    assert _rows(plain) == {"alpha": "value-alpha", "beta": "value-beta"}


def test_the_migration_without_a_key_changes_nothing(
    plain: Database, configure: Configure, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(configure, None, None)
    assert main(["migrate"]) == 1

    assert "NAOS_SECRET_KEYS" in capsys.readouterr().err
    assert _rows(plain) == {"alpha": "value-alpha", "beta": "value-beta"}
    with plain.engine.connect() as connection:
        assert schema.current(connection) == BEFORE_SEALING


def test_a_downgrade_that_cannot_open_every_value_changes_nothing(
    plain: Database, configure: Configure
) -> None:
    assert main(["migrate"]) == 0
    _back_to_sealing(plain)
    sealed = _rows(plain)
    _use(configure, "k1", {"k1": SECOND})

    assert main(["downgrade"]) == 1
    assert _rows(plain) == sealed
    with plain.engine.connect() as connection:
        assert schema.current(connection) == SEALING


def test_a_failure_after_the_first_value_rolls_it_back(
    plain: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    seal = Keyring.seal
    sealed: list[str] = []

    def fails_on_the_second(ring: Keyring, owner: str, value: str) -> str:
        if sealed:
            raise SecretKeyError("the key is gone")
        sealed.append(owner)
        return seal(ring, owner, value)

    monkeypatch.setattr(Keyring, "seal", fails_on_the_second)
    assert main(["migrate"]) == 1

    assert len(sealed) == 1
    assert _rows(plain) == {"alpha": "value-alpha", "beta": "value-beta"}
    with plain.engine.connect() as connection:
        assert schema.current(connection) == BEFORE_SEALING


def test_a_database_without_secrets_migrates_without_a_key(
    settings: Settings, configure: Configure
) -> None:
    _use(configure, None, None)
    assert main(["migrate"]) == 0
