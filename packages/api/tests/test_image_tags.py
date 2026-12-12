"""What an image is for: the tags its build manifest states, and the Runs they let it boot."""

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from naos_api.db import Database
from naos_api.models import ImageTag

HEX = "e" * 64
DIGEST = f"sha256:{HEX}"
URL = "https://images.example.com/naos-sandbox-2.0.0.qcow2"
KEY = {"Idempotency-Key": "key-tags"}
AGENTS = [{"name": "goose", "title": "Goose", "apis": ["openai", "anthropic", "gemini"]}]
SANDBOX = {"sha256": HEX, "console": "hvc0", "tags": ["sandbox"]}


def _register(client: TestClient, **body: Any) -> httpx.Response:
    entry = {"id": "image_gamma", "version": "2.0.0", "digest": DIGEST, "url": URL} | body
    response: httpx.Response = client.post("/api/v1/images", json=entry)
    return response


def test_an_image_without_a_manifest_or_tags_is_an_agent_image(client: TestClient) -> None:
    assert _register(client).json()["tags"] == ["agent"]
    assert client.delete("/api/v1/images/image_gamma").status_code == 204
    assert _register(client, manifest={"sha256": HEX, "agents": AGENTS}).json()["tags"] == ["agent"]


def test_the_manifest_states_the_tags_sorted(client: TestClient) -> None:
    manifest = {"sha256": HEX, "agents": AGENTS, "tags": ["sandbox", "agent"]}

    assert _register(client, manifest=manifest).json()["tags"] == ["agent", "sandbox"]
    assert _register(client, manifest=manifest | {"tags": ["agent", "sandbox"]}).status_code == 200
    assert _register(client, manifest=manifest | {"tags": ["agent"]}).status_code == 409


def test_a_sandbox_image_needs_no_agent(client: TestClient) -> None:
    created = _register(client, manifest=SANDBOX)

    assert (created.status_code, created.json()["tags"]) == (201, ["sandbox"])
    assert created.json()["agents"] is None
    assert _register(client, manifest=SANDBOX).status_code == 200


@pytest.mark.parametrize(
    "manifest",
    [
        {"sha256": HEX, "tags": ["agent"]},
        {"sha256": HEX, "tags": []},
        {"sha256": HEX, "tags": ["sandbox", "sandbox"]},
        {"sha256": HEX, "tags": ["Sandbox"]},
        {"sha256": HEX, "tags": ["s" * 33]},
        {"sha256": HEX, "tags": [f"t{index}" for index in range(9)]},
    ],
)
def test_bad_tags_are_refused(client: TestClient, manifest: dict[str, Any]) -> None:
    assert _register(client, manifest=manifest).status_code == 422


def test_the_catalog_filters_by_tag(client: TestClient) -> None:
    _register(client, manifest=SANDBOX)

    by_tag = {
        tag: [image["id"] for image in client.get("/api/v1/images", params={"tag": tag}).json()]
        for tag in ("sandbox", "agent")
    }

    assert "image_gamma" in by_tag["sandbox"]
    assert "image_gamma" not in by_tag["agent"]


def test_a_run_boots_only_an_agent_image(client: TestClient, spec_body: dict[str, Any]) -> None:
    _register(client, manifest=SANDBOX)
    spec_body["image"] = {"id": "image_gamma", "digest": DIGEST}

    refused = client.post("/api/v1/runs", json=spec_body, headers=KEY)

    assert refused.status_code == 422
    assert refused.json()["error"] == "run_image_not_agent"


def test_a_delete_takes_the_tags(client: TestClient, db: Database) -> None:
    _register(client, manifest=SANDBOX)

    assert client.delete("/api/v1/images/image_gamma").status_code == 204

    with Session(db.engine) as session:
        assert session.exec(select(ImageTag)).all() == []
