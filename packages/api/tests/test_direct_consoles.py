import json
from collections.abc import Callable
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlmodel import Session, select
from starlette.testclient import WebSocketTestSession

from naos_api import credentials, direct_consoles
from naos_api.audit import Who
from naos_api.auth import require_principal
from naos_api.features import EVERY, Feature
from naos_api.lifecycle import RunStatus as S
from naos_api.models import AuditEvent, AuditEventUser, ConsoleTicket, User, UserPassword
from naos_api.routes import console as console_routes
from naos_api.settings import Settings
from naos_api.users import Principal

Register = Callable[..., dict[str, str]]
KEYS = {"k1": "a" * 64}
FINGERPRINT = "f" * 64
SID = "dc_" + "1" * 32
OTHER = "dc_" + "2" * 32


def _bearer(runner: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {runner['token']}"}


def _beat(client: TestClient, runner: dict[str, str], **extra: Any) -> Response:
    response: Response = client.post(
        f"/api/v1/runners/{runner['runner_id']}/heartbeat",
        json={"capacity": 1, **extra},
        headers=_bearer(runner),
    )
    return response


def _started(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> tuple[dict[str, str], str]:
    created = client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-1"})
    run_id: str = created.json()["id"]
    runner = register()
    runner["lease_id"] = _beat(client, runner).json()["lease"]["id"]
    client.get(f"/api/v1/runners/{runner['runner_id']}/runs", headers=_bearer(runner))
    for expected, target in ((S.PENDING, S.STARTING), (S.STARTING, S.STARTED)):
        moved = client.post(
            f"/api/v1/runners/{runner['runner_id']}/runs/{run_id}/transition",
            json={"lease_id": runner["lease_id"], "expected": expected, "target": target},
            headers=_bearer(runner),
        )
        assert moved.status_code == 200, moved.text
    return runner, run_id


def _on(client: TestClient, runner: dict[str, str], enabled: bool = True) -> Response:
    response: Response = client.put(
        f"/api/v1/runners/{runner['runner_id']}/direct-console",
        json={"enabled": enabled, "address": "alpha-01.example.com", "port": 7443},
    )
    return response


def _admin(session: Session, clock: Callable[[], int]) -> tuple[Who, str]:
    admin = session.exec(select(UserPassword)).one()
    admin.must_change = False
    session.add(admin)
    session.commit()
    issued = credentials.issue(session, KEYS, "k1", admin.user_id, clock())
    return Who(admin.user_id, "admin"), issued.credential


def _ticket(session: Session, run_id: str, who: Who, credential: str, now: int) -> str:
    return direct_consoles.issue(session, run_id, who, credential, now).ticket


def _runner_socket(client: TestClient, runner: dict[str, str], run_id: str) -> WebSocketTestSession:
    return client.websocket_connect(
        f"/api/v1/runners/{runner['runner_id']}/runs/{run_id}/console", headers=_bearer(runner)
    )


@pytest.fixture
def keyed(settings: Settings, configure: Callable[..., Settings]) -> None:
    configure(master_keys=KEYS, master_kid="k1")


def test_a_runner_takes_no_direct_attach_until_it_is_turned_on(
    client: TestClient, register: Register
) -> None:
    runner = register()

    read = client.get(f"/api/v1/runners/{runner['runner_id']}/direct-console").json()
    assert read["enabled"] is False and read["port"] is None
    assert _beat(client, runner).json().get("direct_console") is None


def test_turned_on_the_runner_is_told_its_port_and_names_its_certificate(
    client: TestClient, register: Register, session: Session
) -> None:
    runner = register()

    assert _on(client, runner).status_code == 200
    assert _beat(client, runner).json()["direct_console"] == {"port": 7443}
    _beat(client, runner, direct_console={"fingerprint": FINGERPRINT})

    read = client.get(f"/api/v1/runners/{runner['runner_id']}/direct-console").json()
    assert (read["enabled"], read["address"], read["port"], read["fingerprint"]) == (
        True,
        "alpha-01.example.com",
        7443,
        FINGERPRINT,
    )
    assert _on(client, runner, enabled=False).status_code == 200
    assert _beat(client, runner).json()["direct_console"] is None
    changed = session.exec(select(AuditEvent).where(AuditEvent.event == "direct_console_set")).all()
    assert [event.data["enabled"] for event in changed] == [True, False]


@pytest.mark.parametrize(
    "body",
    [
        {"enabled": True, "address": "alpha;rm", "port": 7443},
        {"enabled": True, "address": "alpha", "port": 80},
        {"enabled": True, "address": "alpha", "port": 70000},
        {"enabled": "yes", "address": "alpha", "port": 7443},
    ],
)
def test_a_setting_out_of_shape_is_refused(
    client: TestClient, register: Register, body: dict[str, Any]
) -> None:
    runner = register()

    response = client.put(f"/api/v1/runners/{runner['runner_id']}/direct-console", json=body)

    assert response.status_code == 422


def test_turning_it_on_needs_the_runner_feature(client: TestClient, register: Register) -> None:
    runner = register()
    beta = Principal("usr_" + "b" * 32, "beta", EVERY - {Feature.RUNNERS_MANAGE}, False)
    cast(FastAPI, client.app).dependency_overrides[require_principal] = lambda: beta

    assert _on(client, runner).status_code == 403


def test_a_ticket_is_refused_while_the_runner_is_off_or_has_no_certificate(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    runner, run_id = _started(client, register, spec_body)

    off = client.post(f"/api/v1/runs/{run_id}/attach/direct")
    _on(client, runner)
    uncertain = client.post(f"/api/v1/runs/{run_id}/attach/direct")

    assert (off.status_code, off.json()["error"]) == (409, "direct_console_off")
    assert (uncertain.status_code, uncertain.json()["error"]) == (409, "direct_console_off")


def test_a_ticket_names_the_runner_and_only_its_hash_is_kept(
    client: TestClient, register: Register, spec_body: dict[str, Any], session: Session
) -> None:
    runner, run_id = _started(client, register, spec_body)
    _on(client, runner)
    _beat(client, runner, direct_console={"fingerprint": FINGERPRINT})

    granted = client.post(f"/api/v1/runs/{run_id}/attach/direct").json()

    assert (granted["address"], granted["port"], granted["fingerprint"]) == (
        "alpha-01.example.com",
        7443,
        FINGERPRINT,
    )
    held = session.exec(select(ConsoleTicket)).all()
    assert len(held) == 1 and granted["ticket"] not in held[0].digest
    assert held[0].run_id == run_id and held[0].runner_id == runner["runner_id"]


def test_a_run_whose_vm_is_not_up_gets_no_ticket(
    client: TestClient, register: Register, spec_body: dict[str, Any]
) -> None:
    runner, _ = _started(client, register, spec_body)
    _on(client, runner)
    _beat(client, runner, direct_console={"fingerprint": FINGERPRINT})
    waiting = client.post("/api/v1/runs", json=spec_body, headers={"Idempotency-Key": "key-2"})

    refused = client.post(f"/api/v1/runs/{waiting.json()['id']}/attach/direct")

    assert (refused.status_code, refused.json()["error"]) == (409, "direct_console_run_not_running")


def _attached(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    session: Session,
    clock: Callable[[], int],
) -> tuple[dict[str, str], str, Who, str]:
    runner, run_id = _started(client, register, spec_body)
    _on(client, runner)
    _beat(client, runner, direct_console={"fingerprint": FINGERPRINT})
    who, credential = _admin(session, clock)
    return runner, run_id, who, credential


@pytest.mark.usefixtures("keyed")
def test_the_runner_redeems_a_ticket_once_and_the_attach_is_audited_with_the_user(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    session: Session,
    clock: Callable[[], int],
) -> None:
    runner, run_id, who, credential = _attached(client, register, spec_body, session, clock)
    ticket = _ticket(session, run_id, who, credential, clock())

    with _runner_socket(client, runner, run_id) as shipped:
        shipped.send_text(json.dumps({"direct": SID, "ticket": ticket}))
        assert json.loads(shipped.receive_text()) == {
            "direct": SID,
            "attached": True,
            "user": "admin",
        }
        shipped.send_text(json.dumps({"direct": OTHER, "ticket": ticket}))
        assert json.loads(shipped.receive_text()) == {
            "direct": OTHER,
            "refused": "the ticket was refused",
        }

    attached = session.exec(select(AuditEvent).where(AuditEvent.event == "console_attached")).all()
    assert [(event.run_id, event.data) for event in attached] == [(run_id, {"mode": "direct"})]
    linked = session.exec(select(AuditEventUser)).all()
    assert [(row.event_id, row.user_name) for row in linked if row.event_id == attached[0].id] == [
        (attached[0].id, "admin")
    ]


@pytest.mark.usefixtures("keyed")
@pytest.mark.parametrize("wrong", ["expired", "other run", "other runner", "forged"])
def test_a_ticket_out_of_its_bounds_is_refused(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    session: Session,
    clock: Callable[[], int],
    advance: Callable[[int], None],
    wrong: str,
) -> None:
    runner, run_id, who, credential = _attached(client, register, spec_body, session, clock)
    ticket = _ticket(session, run_id, who, credential, clock())
    if wrong == "expired":
        advance(direct_consoles.TICKET_SECONDS + 1)
    elif wrong == "forged":
        ticket = "A" * 43
    elif wrong == "other run":
        row = session.exec(select(ConsoleTicket)).one()
        row.run_id = "run_" + "0" * 32
        session.add(row)
        session.commit()
    else:
        row = session.exec(select(ConsoleTicket)).one()
        row.runner_id = "rnr_" + "0" * 32
        session.add(row)
        session.commit()

    with _runner_socket(client, runner, run_id) as shipped:
        shipped.send_text(json.dumps({"direct": SID, "ticket": ticket}))
        answer = json.loads(shipped.receive_text())

    assert answer == {"direct": SID, "refused": "the ticket was refused"}


@pytest.mark.usefixtures("keyed")
def test_a_direct_attach_shares_the_claim_and_records_its_typing_once(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    session: Session,
    clock: Callable[[], int],
) -> None:
    runner, run_id, who, credential = _attached(client, register, spec_body, session, clock)
    ticket = _ticket(session, run_id, who, credential, clock())

    with _runner_socket(client, runner, run_id) as shipped:
        shipped.send_text(json.dumps({"direct": SID, "ticket": ticket}))
        shipped.receive_text()
        shipped.send_text(json.dumps({"direct": SID, "cols": 120, "rows": 30, "take": True}))
        assert json.loads(shipped.receive_text()) == {
            "cols": 120,
            "rows": 30,
            "owner": SID,
            "redraw": True,
        }
        assert json.loads(shipped.receive_text()) == {
            "direct": SID,
            "driving": True,
            "cols": 120,
            "rows": 30,
        }
        for _ in range(2):
            shipped.send_text(json.dumps({"direct": SID, "typing": True}))
            assert json.loads(shipped.receive_text()) == {"direct": SID, "typing": True}

    typed = session.exec(select(AuditEvent).where(AuditEvent.event == "console_typing")).all()
    assert [event.data for event in typed] == [{"view": "terminal", "mode": "direct"}]


@pytest.mark.usefixtures("keyed")
def test_a_frame_for_an_attach_the_api_never_took_is_ignored(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    session: Session,
    clock: Callable[[], int],
) -> None:
    runner, run_id, who, credential = _attached(client, register, spec_body, session, clock)
    ticket = _ticket(session, run_id, who, credential, clock())

    with _runner_socket(client, runner, run_id) as shipped:
        shipped.send_text(json.dumps({"direct": OTHER, "typing": True}))
        shipped.send_text(json.dumps({"direct": OTHER, "cols": 80, "rows": 24, "take": True}))
        shipped.send_text(json.dumps({"direct": "not-an-id", "ticket": ticket}))
        shipped.send_text(json.dumps({"direct": SID, "ticket": ticket}))
        assert json.loads(shipped.receive_text())["direct"] == SID

    assert session.exec(select(AuditEvent).where(AuditEvent.event == "console_typing")).all() == []


@pytest.mark.usefixtures("keyed")
@pytest.mark.parametrize("end", ["logout", "off", "disabled"])
def test_a_direct_attach_ends_with_the_login_the_setting_or_the_user(
    client: TestClient,
    register: Register,
    spec_body: dict[str, Any],
    session: Session,
    clock: Callable[[], int],
    monkeypatch: pytest.MonkeyPatch,
    end: str,
) -> None:
    monkeypatch.setattr(console_routes, "RECHECK_SECONDS", 0.05)
    runner, run_id, who, credential = _attached(client, register, spec_body, session, clock)
    ticket = _ticket(session, run_id, who, credential, clock())

    with _runner_socket(client, runner, run_id) as shipped:
        shipped.send_text(json.dumps({"direct": SID, "ticket": ticket}))
        shipped.receive_text()
        if end == "logout":
            credentials.bump(session, who.user_id, clock())
            session.commit()
        elif end == "off":
            _on(client, runner, enabled=False)
        else:
            user = session.get(User, who.user_id)
            assert user is not None
            user.disabled_at = clock()
            session.add(user)
            session.commit()
        answer = json.loads(shipped.receive_text())

    assert answer == {"direct": SID, "end": "the direct attach is no longer allowed"}


@pytest.mark.usefixtures("keyed")
def test_a_direct_attach_outlives_the_hour_of_its_credential(
    client: TestClient, session: Session, clock: Callable[[], int]
) -> None:
    who, credential = _admin(session, clock)

    later = clock() + credentials.CREDENTIAL_SECONDS + 60
    ended = clock() + credentials.SESSION_SECONDS + 1

    assert credentials.login_holds(session, credential, later)
    assert not credentials.login_holds(session, credential, ended)
