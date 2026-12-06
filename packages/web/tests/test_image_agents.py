"""The agents of an image in the web, its manifest at registration, and the start models."""

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stub_api import IMAGES, MODELPOL, POLICIES, WRITES

from naos_web.harness import APIS, HARNESSES

HX = {"HX-Request": "true"}
AGENTS = "naos-agents"
OLD = "naos-agents-old"
DIGEST = "sha256:" + "e" * 64
FORM = {
    "id": "image_epsilon",
    "version": "2026.09.2",
    "digest": DIGEST,
    "url": "https://mirror.example.net/pub/epsilon.qcow2",
}
MANIFEST = {
    "sha256": "e" * 64,
    "agents": [
        {"name": "goose", "title": "Goose", "apis": ["openai"]},
        {"name": "claude", "title": "Claude Code", "apis": ["anthropic"], "subscription": True},
    ],
}
MODEL = {
    "kind": "model",
    "name": "model_alpha",
    "max_input": "2000000",
    "max_output": "200000",
    "providers.0.name": "claude",
    "providers.0.api": "anthropic",
    "providers.0.url": "https://api.anthropic.com",
    "providers.0.models": "beta-pro, beta-lite",
    "providers.0.credential": "alpha-key",
}


@pytest.fixture(autouse=True)
def writes() -> Iterator[list[Any]]:
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def _rows(body: str) -> dict[str, list[str]]:
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", body.split("<tbody>", 1)[1], re.S)
    cells = [
        [cell.strip() for cell in re.findall(r">([^<>]+)<", row) if cell.strip()] for row in rows
    ]
    return {found[0]: found for found in cells}


def _select(body: str, name: str) -> str:
    return body[body.index(f'name="{name}"') :].split("</select>")[0]


def test_the_agents_tab_lists_every_agent_the_image_states(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = next(row for row in IMAGES if row["id"] == AGENTS)
    stated = [agent for agent in image["agents"] if agent["name"] != "kimi"]
    monkeypatch.setitem(image, "agents", stated)

    body = client.get(f"/images/{AGENTS}/agents", headers=HX).text
    rows = _rows(body)

    assert "AGENTS · 6 OF 7" in body
    assert "from the build manifest" in body
    assert list(rows) == sorted(HARNESSES)
    assert rows["kimi"][:3] == ["kimi", "Kimi Code", "NOT IN IMAGE"]
    assert "a Run naming it is refused" in rows["kimi"]
    assert rows["claude"][2:5] == ["IN IMAGE", "anthropic", "api key or subscription"]
    assert "skips models of other apis" in rows["codex"]
    assert re.search(r'run__tab--active"\s+href="/images/naos-agents/agents"', body)


def test_an_image_without_a_manifest_states_no_agent(client: TestClient) -> None:
    body = client.get(f"/images/{OLD}/agents", headers=HX).text

    assert "AGENTS · 0 OF 7" in body
    assert "registered without a manifest" in body
    assert body.count(">NOT STATED<") == len(HARNESSES)


@pytest.mark.parametrize(
    ("image", "fact"),
    [
        (AGENTS, "7 of 7 · from the build manifest"),
        (OLD, "not stated · registered without a manifest"),
    ],
)
def test_the_overview_counts_the_agents(client: TestClient, image: str, fact: str) -> None:
    body = client.get(f"/images/{image}", headers=HX).text

    assert re.search(rf"<dt>Agents</dt>\s*<dd>\s*{re.escape(fact)}\s*</dd>", body)


def test_a_chosen_manifest_is_read_before_it_is_posted(
    client: TestClient, writes: list[Any]
) -> None:
    form = FORM | {"manifest": json.dumps(MANIFEST), "manifest_name": "naos-agents-0.5.2.json"}

    body = client.post("/images/register", data=form | {"step": "manifest"}, headers=HX).text
    other = client.post(
        "/images/register", data=form | {"step": "manifest", "digest": "sha256:" + "f" * 64}
    ).text

    assert "read 2 agents: claude · goose · sha256 matches" in body
    assert "naos-agents-0.5.2.json" in body
    assert "its sha256 is not the digest" in other
    assert writes == []


def test_registration_posts_the_manifest(client: TestClient, writes: list[Any]) -> None:
    form = FORM | {"manifest": json.dumps(MANIFEST)}

    response = client.post("/images/register", data=form, headers=HX)

    assert response.headers["HX-Redirect"] == "/images/image_epsilon"
    assert writes[0][2]["manifest"] == MANIFEST


def test_a_manifest_that_is_not_json_is_refused_in_the_dialog(
    client: TestClient, writes: list[Any]
) -> None:
    body = client.post("/images/register", data=FORM | {"manifest": "[1"}, headers=HX).text

    assert "the agents manifest is not the json file the image build writes" in body
    assert writes == []


def test_new_run_offers_the_agents_of_the_image(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = next(row for row in IMAGES if row["id"] == AGENTS)
    monkeypatch.setitem(image, "agents", image["agents"][:2])
    form = {"key": "dialog-alpha", "profile": "prof_a93e07", "image": AGENTS}

    plain = client.post("/runs/new/configure", data=form | {"harness": "claude"}, headers=HX).text
    chosen = client.post("/runs/new/configure", data=form | {"harness": "kimi"}, headers=HX).text
    old = client.post("/runs/new/configure", data=form | {"image": OLD}, headers=HX).text

    offered = re.findall(r'<option value="([^"]+)"', _select(plain, "harness"))
    assert {"claude", "codex"} <= set(offered) and "kimi" not in offered
    assert "Goose · not in this image" in _select(chosen, "harness")
    assert "has no Goose" in chosen
    assert len(re.findall(r"<option ", _select(old, "harness"))) == len(HARNESSES)


def test_the_policy_form_offers_each_agent_the_models_it_speaks(client: TestClient) -> None:
    body = client.post("/policies/new", data=MODEL | {"max_input": "plenty"}, headers=HX).text

    assert "START MODELS · 0 SET" in body
    assert re.findall(r'<option value="([^"]+)"', _select(body, "start.goose")) == [
        "beta-pro",
        "beta-lite",
    ]
    codex = _select(body, "start.codex")
    assert " disabled" in codex and "no openai model here" in codex
    assert "first model · beta-pro" in _select(body, "start.claude")


def test_a_start_model_reaches_the_document_and_back(client: TestClient, writes: list[Any]) -> None:
    form = MODEL | {"start.claude": "beta-lite"}

    client.post("/policies/new", data=form, headers=HX)
    shown = client.post("/policies/new", data=form | {"max_input": "plenty"}, headers=HX).text

    assert writes[0][2]["document"]["start"] == {"claude": "beta-lite"}
    assert re.search(r'<option value="beta-lite"\s+selected>', _select(shown, "start.claude"))
    assert "START MODELS · 1 SET" in shown


def test_the_policy_view_shows_its_start_models(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = next(row for row in POLICIES if row["id"] == MODELPOL)
    monkeypatch.setitem(policy, "document", policy["document"] | {"start": {"codex": "alpha-mini"}})

    body = client.get(f"/policies/{MODELPOL}", headers=HX).text

    assert "START MODELS · 1" in body
    assert re.search(r"<dt>Codex · codex</dt>\s*<dd>\s*alpha-mini · alpha\s*</dd>", body)


def test_the_web_knows_the_apis_the_build_states() -> None:
    built = json.loads((Path(__file__).parents[3] / "packer/agents/agents.json").read_text())

    assert {agent["name"]: tuple(agent["apis"]) for agent in built} == APIS
