import re
from collections.abc import Iterator
from typing import Any

import pytest
import stub_api
from fastapi.testclient import TestClient
from stub_api import AGENT_POLICY, AGENT_POLICY_ID, CHANGED, POLICIES, WRITES

HX = {"HX-Request": "true"}
ROW = '<tr class="runs-table__row"'


@pytest.fixture(autouse=True)
def writes(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    monkeypatch.setattr(stub_api, "POLICIES", [*POLICIES, AGENT_POLICY])
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def flat(body: str) -> str:
    return re.sub(r"\s+", " ", body)


def test_the_nav_places_a2a_after_mcp(client: TestClient) -> None:
    body = client.get("/a2a").text

    assert re.findall(r'class="nav__item[^"]*"\s+href="(/[a-z0-9]+)"', body)[-5:] == [
        "/mcp",
        "/a2a",
        "/secrets",
        "/audit",
        "/users",
    ]
    assert "A2A agents</h1>" in body


def test_the_list_tells_pinned_changed_disabled_and_unpinned_apart(client: TestClient) -> None:
    body = flat(client.get("/a2a").text)

    assert body.count(ROW) == 4
    assert re.findall(r'class="tile__number">([^<]+)<', body) == ["4", "3", "1", "2"]
    assert "4 agents \u00b7 3 pinned \u00b7 named by 1 policy \u00b7 held by 2 runs" in body
    for pill in ("PINNED", "CARD CHANGED", "DISABLED", "NOT PINNED"):
        assert f">{pill}<" in body
    assert "calls refused until pinned again" in body
    assert "X-Api-Key \u00b7" in body
    assert "a2a_alpha" in body
    assert "timeout \u00b7 calls \u00b7 64 KiB in" in body


@pytest.mark.parametrize(
    ("params", "names"),
    [
        ({"state": "not-pinned"}, ["delta"]),
        ({"state": "disabled"}, ["gamma"]),
        ({"state": "unused"}, ["beta", "gamma", "delta"]),
        ({"q": "192.0.2.20"}, ["delta"]),
    ],
)
def test_search_and_filters_narrow_the_table(
    client: TestClient, params: dict[str, str], names: list[str]
) -> None:
    body = client.get("/a2a", params=params, headers=HX).text

    assert re.findall(r'hx-get="/a2a/([a-z]+)"\s+hx-target="#overlay"\s+hx-trigger', body) == names


def test_the_popup_shows_the_entry_policies_runs_and_card(client: TestClient) -> None:
    body = flat(client.get("/a2a/alpha", headers=HX).text)

    assert "64 KiB per message" in body
    assert "peer search \u00b7 max 4 tasks \u00b7 with 1 other peer" in body
    assert "current entry" in body and "an older entry" in body
    assert "Alpha Search \u00b7 v1.4" in body
    assert "runner rnr_alpha \u00b7 matches" in body
    pin = r'<button class="button button--outline"\s+type="submit"\s+disabled>Pin card'
    assert re.search(pin, body)
    assert 'href="/a2a/alpha/disable"' in body


def test_a_changed_card_can_be_pinned_by_its_read_digest(
    client: TestClient, writes: list[Any]
) -> None:
    body = flat(client.get("/a2a/beta", headers=HX).text)
    moved = client.post("/a2a/beta/pin", data={"digest": CHANGED}, headers=HX)

    assert "a2a agent \u00b7 read differs from pinned" in body
    assert f'value="{CHANGED}"' in body
    assert "\u00b7 differs" in body
    assert moved.headers["HX-Redirect"] == "/a2a/beta"
    assert writes == [("POST", "/a2a-agents/beta/pin", {"digest": CHANGED}, None)]


def test_a_stale_pin_comes_back_with_its_reason(client: TestClient) -> None:
    body = client.post("/a2a/alpha/pin", data={"digest": "sha256:" + "0" * 64}, headers=HX).text

    assert "the card changed since it was read" in body


def test_read_card_shows_why_no_runner_read_it(client: TestClient, writes: list[Any]) -> None:
    body = flat(client.post("/a2a/delta/card", headers=HX).text)

    assert "the card is unreachable" in body
    assert "plain http" in body
    assert writes == [("POST", "/a2a-agents/delta/card", {}, None)]


def test_register_posts_the_entry_and_opens_it(client: TestClient, writes: list[Any]) -> None:
    form = client.get("/a2a/_new", headers=HX).text
    fields = {
        "name": "epsilon",
        "card_url": "https://epsilon.example.com/card",
        "credential": "alpha-token",
        "auth": "header",
        "header": "X-Api-Key",
        "timeout": "20",
        "calls": "90",
        "kib": "16",
    }
    moved = client.post("/a2a/_new", data=fields, headers=HX)

    assert "Register A2A agent" in form
    assert '<option value="alpha-token"' in form
    assert moved.headers["HX-Redirect"] == "/a2a/epsilon"
    assert writes[0][2] == {
        "name": "epsilon",
        "card_url": "https://epsilon.example.com/card",
        "credential": "alpha-token",
        "auth": "header",
        "header": "X-Api-Key",
        "timeout_seconds": 20,
        "max_calls_per_minute": 90,
        "max_input_bytes": 16384,
    }


def test_a_refused_register_keeps_what_was_typed(client: TestClient) -> None:
    fields = {"name": "alpha", "card_url": "https://alpha.example.com/card", "timeout": "30"}
    body = client.post("/a2a/_new", data=fields | {"calls": "60", "kib": "64"}, headers=HX).text
    typed = client.post("/a2a/_new", data=fields | {"calls": "60", "kib": "lots"}, headers=HX).text

    assert "Refused: an a2a agent with this name already exists." in body
    assert 'value="https://alpha.example.com/card"' in body
    assert "message limit must be a whole number" in typed


def test_edit_sends_only_what_changed(client: TestClient, writes: list[Any]) -> None:
    form = client.get("/a2a/beta/edit", headers=HX).text
    fields = {
        "card_url": "https://beta.example.com/card",
        "credential": "alpha-token",
        "auth": "bearer",
        "header": "X-Api-Key",
        "timeout": "30",
        "calls": "60",
        "kib": "64",
    }
    moved = client.post("/a2a/beta/edit", data=fields, headers=HX)

    assert "readonly" in form and 'value="X-Api-Key"' in form
    assert moved.headers["HX-Redirect"] == "/a2a/beta"
    assert writes == [("PATCH", "/a2a-agents/beta", {"auth": "bearer", "header": None}, None)]


def test_disable_asks_first_and_names_what_changes(client: TestClient, writes: list[Any]) -> None:
    body = flat(client.get("/a2a/alpha/disable", headers=HX).text)
    moved = client.post("/a2a/alpha/disable", headers=HX)

    assert "Disable alpha?" in body
    assert "loses peer alpha" in body
    assert f'href="/policies/{AGENT_POLICY_ID}"' in body
    assert moved.headers["HX-Redirect"] == "/a2a/alpha"
    assert writes == [("POST", "/a2a-agents/alpha/disable", {}, None)]


def test_a_disabled_agent_offers_enable(client: TestClient, writes: list[Any]) -> None:
    body = client.get("/a2a/gamma", headers=HX).text
    moved = client.post("/a2a/gamma/enable", headers=HX)

    assert 'hx-post="/a2a/gamma/enable"' in body
    assert moved.headers["HX-Redirect"] == "/a2a/gamma"
    assert writes == [("POST", "/a2a-agents/gamma/enable", {}, None)]


def test_a_policy_with_a_remote_peer_reads_on_the_policies_page(client: TestClient) -> None:
    listed = flat(client.get("/policies", params={"kind": "a2a"}).text)
    shown = flat(client.get(f"/policies/{AGENT_POLICY_ID}", headers=HX).text)

    assert "search \u2192 agent alpha" in listed
    assert "PEER sandbox \u2192 beta, PEER search \u2192 agent alpha" in shown
    assert "Remote agents" in shown


def test_the_a2a_form_adds_a_remote_peer(client: TestClient, writes: list[Any]) -> None:
    fields = {"kind": "a2a", "name": "a2a_gamma", "peer": "sandbox", "max_tasks": "2"}
    added = client.post("/policies/new", data=fields | {"step": "add:agents"}, headers=HX).text
    response = client.post(
        "/policies/new",
        data=fields | {"agents.0.name": "search", "agents.0.agent": "alpha"},
        headers=HX,
    )

    assert "REMOTE AGENTS \u00b7 1 OF 8" in added
    assert '<option value="alpha"' in added and "alpha \u00b7 card pinned" in added
    assert '<option value="gamma"' not in added
    assert response.headers["HX-Redirect"] == "/policies/a2apol_new001"
    assert writes[-1][2]["document"] == {
        "peers": [{"name": "search", "agent": "alpha"}],
        "max_tasks": 2,
    }


def test_new_from_this_maps_both_peers_back(client: TestClient) -> None:
    body = client.get(f"/policies/{AGENT_POLICY_ID}/new", headers=HX).text

    assert re.search(r'value="beta"\s+selected', body)
    assert 'name="agents.0.name"' in body and 'value="search"' in body
    assert re.search(r'value="alpha"\s+selected', body)
