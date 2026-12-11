import ast
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import naos_api
from naos_api import errors
from naos_api.body_limit import MAX_BODY_BYTES
from naos_api.routes.deps import CODE

SOURCE = Path(naos_api.__file__).parent


def test_a_refusal_answers_its_code_and_the_log_keeps_its_text(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="naos_api.routes.deps")

    refused = client.get("/api/v1/runs/run_missing")

    body = refused.json()
    assert refused.status_code == 404
    assert set(body) == {"error", "error_id"} and body["error"] == "run_not_found"
    assert f"refused {body['error_id']} run_not_found: run run_missing does not exist" in (
        caplog.text
    )


def test_an_unsigned_request_answers_a_code_and_keeps_its_challenge(
    raw_client: TestClient,
) -> None:
    refused = raw_client.get("/api/v1/runs")

    assert refused.status_code == 401
    assert refused.json()["error"] == "not_signed"
    assert refused.headers["www-authenticate"] == "Bearer"


def test_the_framework_answers_a_code_of_its_status(client: TestClient) -> None:
    refused = client.get("/api/v1/nowhere")

    assert refused.status_code == 404
    assert set(refused.json()) == {"error", "error_id"}
    assert refused.json()["error"] == "http_404"


def test_a_body_past_the_limit_answers_a_code(client: TestClient) -> None:
    refused = client.post(
        "/api/v1/policies",
        content=b"{}",
        headers={"Content-Type": "application/json", "Content-Length": str(MAX_BODY_BYTES + 1)},
    )

    assert refused.status_code == 413
    assert refused.json()["error"] == "body_too_large"


def _codes() -> set[str]:
    found = {
        cls.code for cls in vars(errors).values() if isinstance(cls, type) and hasattr(cls, "code")
    }
    for path in SOURCE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.keyword)
                and node.arg == "code"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                found.add(node.value.value)
    return found


def test_every_code_is_a_short_name_and_never_text() -> None:
    codes = _codes()

    assert len(codes) > 100
    assert all(CODE.fullmatch(code) for code in codes), sorted(codes)
