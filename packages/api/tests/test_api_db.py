from collections.abc import Iterator
from typing import Annotated

import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient
from sqlmodel import Session
from starlette.responses import PlainTextResponse
from starlette.types import Receive, Scope, Send

from naos_api.app import create_app
from naos_api.db import get_session
from naos_api.models import Secret
from naos_api.no_nul import NoNul
from naos_api.sealing import keyring
from naos_api.settings import Settings


def test_session_dependency_uses_app_engine(settings: Settings) -> None:
    app = create_app()

    @app.get("/probe")
    def probe(request: Request, session: Annotated[Session, Depends(get_session)]) -> bool:
        return session.get_bind() is request.app.state.db.engine

    assert TestClient(app).get("/probe").json() is True


def test_a_failed_statement_carries_no_bound_value(session: Session) -> None:
    sealed = keyring().seal("sec_a", "secret-alpha-value")
    session.add(Secret(id="sec_" + "a" * 32, name="alpha", value=sealed, expires_at=None))
    session.commit()
    session.add(Secret(id="sec_" + "b" * 32, name="alpha", value=sealed))

    try:
        session.commit()
    except Exception as err:  # noqa: BLE001  the driver's error class differs per database
        failed = str(err)
    else:
        pytest.fail("a second secret named alpha was stored")

    assert "INSERT" in failed
    assert sealed not in failed


def test_an_internal_error_answers_an_id_the_log_holds(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app()

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("driver said secret-gamma-value")

    answer = TestClient(app, raise_server_exceptions=False).get("/boom")

    assert answer.status_code == 500
    body = answer.json()
    assert body["error"] == "internal"
    assert "secret-gamma-value" not in answer.text
    logged = [record for record in caplog.records if body["error_id"] in record.getMessage()]
    assert logged
    assert "secret-gamma-value" in str(logged[0].exc_info)


def test_a_body_past_the_limit_is_refused_before_a_route_reads_it(client: TestClient) -> None:
    declared = client.post(
        "/api/v1/secrets",
        content=b"{}",
        headers={"Content-Type": "application/json", "Content-Length": str(64 * 1024 * 1024)},
    )

    def chunks() -> Iterator[bytes]:
        for _ in range(40):
            yield b" " * (1024 * 1024)

    streamed = client.post(
        "/api/v1/secrets", content=chunks(), headers={"Content-Type": "application/json"}
    )

    assert (declared.status_code, streamed.status_code) == (413, 413)


def test_a_nul_anywhere_in_a_request_is_refused_as_invalid(client: TestClient) -> None:
    answers = [
        client.get("/api/v1/profiles", params={"q": "alpha\x00"}),
        client.get("/api/v1/policies?q=%2B%00%5E&kind=mcp"),
        client.get("/api/v1/audit", params={"event": "\x00"}),
        client.get("/api/v1/runs/run_%00"),
        client.post("/api/v1/secrets", json={"name": "alpha\u0000", "value": "v"}),
        client.post(
            "/api/v1/secrets",
            content=b'{"name": "alpha", "value": "\\\\\\u0000"}',
            headers={"Content-Type": "application/json"},
        ),
    ]

    assert [answer.status_code for answer in answers] == [422] * len(answers)
    assert answers[0].json()["detail"][0]["msg"] == "text cannot hold a NUL character"


def test_an_escaped_backslash_before_u0000_is_text(client: TestClient) -> None:
    answer = client.post(
        "/api/v1/secrets",
        content=b'{"name": "alpha", "value": "\\\\u0000"}',
        headers={"Content-Type": "application/json"},
    )

    assert answer.status_code == 201, answer.text


def test_integers_past_the_column_range_are_refused_as_invalid(client: TestClient) -> None:
    huge = 2**31
    answers = [
        client.get("/api/v1/profiles", params={"offset": huge}),
        client.get("/api/v1/runs", params={"offset": huge}),
        client.get("/api/v1/audit", params={"since": huge}),
        client.post("/api/v1/secrets", json={"name": "alpha", "value": "v", "expires_at": huge}),
    ]

    assert [answer.status_code for answer in answers] == [422] * len(answers)


def test_a_422_is_documented_as_a_code_or_a_validation_list(settings: Settings) -> None:
    schema = create_app().openapi()
    answer = schema["paths"]["/api/v1/policies"]["post"]["responses"]["422"]

    properties = answer["content"]["application/json"]["schema"]["properties"]
    assert properties["detail"]["type"] == "array"
    assert properties["error"] == properties["error_id"] == {"type": "string"}


def test_a_nul_in_a_json_body_never_reaches_the_app() -> None:
    reached: list[bytes] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        reached.append((await receive())["body"])
        await PlainTextResponse("ok")(scope, receive, send)

    guarded = TestClient(NoNul(app))
    json_type = {"Content-Type": "application/json"}

    refused = guarded.post("/", content=rb'{"a": "x\u0000"}', headers=json_type)
    escaped = guarded.post("/", content=rb'{"a": "\\\u0000"}', headers=json_type)
    kept = guarded.post("/", content=rb'{"a": "\\u0000"}', headers=json_type)

    assert (refused.status_code, escaped.status_code, kept.status_code) == (422, 422, 200)
    assert reached == [rb'{"a": "\\u0000"}']


def test_no_answer_may_be_cached_and_no_slash_redirect_echoes_the_host(client: TestClient) -> None:
    listed = client.get("/api/v1/profiles")
    slashed = client.get(
        "/api/v1/profiles/", headers={"Host": "evil.example"}, follow_redirects=False
    )

    assert listed.headers["cache-control"] == "no-store"
    assert slashed.status_code == 404
    assert "location" not in slashed.headers
    assert slashed.headers["cache-control"] == "no-store"
