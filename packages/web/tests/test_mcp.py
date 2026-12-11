import re
from collections.abc import Iterator
from typing import Any

import pytest
import stub_api
from fastapi.testclient import TestClient
from stub_api import MCPPOL, WRITES, policy_row

from naos_web.servers import plain_note

HX = {"HX-Request": "true"}
PLAIN = "http://192.0.2.10:8765/mcp"
ROW = '<tr class="runs-table__row"'


@pytest.fixture(autouse=True)
def writes() -> Iterator[list[Any]]:
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def flat(body: str) -> str:
    return re.sub(r"\s+", " ", body)


def test_the_nav_places_mcp_between_policies_and_secrets(client: TestClient) -> None:
    body = client.get("/mcp").text

    assert re.findall(r'class="nav__item[^"]*"\s+href="(/[a-z]+)"', body)[-5:] == [
        "/policies",
        "/mcp",
        "/secrets",
        "/audit",
        "/users",
    ]
    assert "MCP servers</h1>" in body


def test_the_tiles_count_every_server(client: TestClient) -> None:
    body = flat(client.get("/mcp", params={"state": "disabled"}).text)

    assert re.findall(r'class="tile__number">([^<]+)<', body) == ["6", "5", "1", "2"]
    assert "6 servers \u00b7 3 external \u00b7 named by 1 policy \u00b7 held by 2 runs" in body
    assert "3 external \u00b7 3 built-in" in body
    assert body.count(ROW) == 1


def test_a_row_names_the_entry_its_policies_and_runs(client: TestClient) -> None:
    body = flat(client.get("/mcp").text)

    assert body.count(ROW) == 6
    assert "https://alpha.example.com/mcp" in body
    assert "https \u00b7 Streamable HTTP" in body
    assert "http \u00b7 Streamable HTTP" in body
    assert 'href="/secrets/alpha-token"' in body
    assert "30s \u00b7 60/min" in body
    assert f'href="/policies/{MCPPOL}"' in body
    assert "1 started \u00b7 1 pending" in body
    assert "new Runs naming it are refused" in body
    assert "1 policy \u00b7 1 secret granted" in body
    assert "set by the network policy" in body


@pytest.mark.parametrize(
    ("params", "names"),
    [
        ({"state": "external"}, ["alpha", "beta", "gamma"]),
        ({"state": "built-in"}, ["shell", "network", "secrets"]),
        ({"state": "unused"}, ["gamma", "network"]),
        ({"q": "alpha-token"}, ["alpha"]),
        ({"q": "127.0.0.1:8765"}, ["beta"]),
    ],
)
def test_search_and_filters_narrow_the_table(
    client: TestClient, params: dict[str, str], names: list[str]
) -> None:
    body = client.get("/mcp", params=params, headers=HX).text

    assert re.findall(r'hx-get="/mcp/([a-z-]+)"\s+hx-target="#overlay"\s+hx-trigger', body) == names


def test_the_popup_shows_the_entry_runs_and_calls(client: TestClient) -> None:
    body = flat(client.get("/mcp/alpha", headers=HX).text)

    assert "30 s per call" in body
    assert "tools appear as alpha__&lt;tool&gt;" in body
    assert 'hx-get="/runs/run_9f21c4"' in body
    assert "current entry" in body
    assert "an older entry" in body
    assert "212 \u00b7 4 denied" in body
    assert 'href="/audit/ev_mcp_fail"' in body
    assert 'href="/mcp/alpha/disable"' in body
    assert 'href="/mcp/alpha/edit"' in body


def test_a_built_in_server_has_no_edit_or_disable(client: TestClient) -> None:
    body = client.get("/mcp/shell", headers=HX).text

    assert "BUILT-IN" in body
    assert "/mcp/shell/edit" not in body
    assert "/mcp/shell/disable" not in body
    assert "held through a rule" in body


def test_a_disabled_server_offers_enable(client: TestClient, writes: list[Any]) -> None:
    body = client.get("/mcp/gamma", headers=HX).text
    moved = client.post("/mcp/gamma/enable", headers=HX)

    assert 'hx-post="/mcp/gamma/enable"' in body
    assert moved.headers["HX-Redirect"] == "/mcp/gamma"
    assert writes == [("POST", "/mcp-servers/gamma/enable", {}, None)]


def test_register_posts_the_entry_and_opens_it(client: TestClient, writes: list[Any]) -> None:
    form = client.get("/mcp/_new", headers=HX).text
    fields = {
        "name": "delta",
        "url": "https://delta.example.com/mcp",
        "credential": "alpha-token",
        "timeout": "20",
        "calls": "90",
    }
    moved = client.post("/mcp/_new", data=fields, headers=HX)

    assert "Register MCP server" in form
    assert '<option value="alpha-token"' in form
    assert moved.headers["HX-Redirect"] == "/mcp/delta"
    assert writes[0][2] == {
        "name": "delta",
        "url": "https://delta.example.com/mcp",
        "credential": "alpha-token",
        "timeout_seconds": 20,
        "max_calls_per_minute": 90,
    }


def test_a_refused_register_comes_back_with_its_reason(client: TestClient) -> None:
    fields = {"name": "alpha", "url": "https://alpha.example.com/mcp", "timeout": "30"}
    body = client.post("/mcp/_new", data=fields | {"calls": "60"}, headers=HX).text
    typed = client.post("/mcp/_new", data=fields | {"calls": "many"}, headers=HX).text

    assert "Refused: another mcp server already has this name." in body
    assert 'value="https://alpha.example.com/mcp"' in body
    assert "calls per minute must be a whole number" in typed


def test_edit_sends_only_what_changed(client: TestClient, writes: list[Any]) -> None:
    form = client.get("/mcp/alpha/edit", headers=HX).text
    fields = {"url": "https://alpha.example.com/mcp", "credential": "", "timeout": "10"}
    moved = client.post("/mcp/alpha/edit", data=fields | {"calls": "60"}, headers=HX)

    assert "readonly" in form
    assert moved.headers["HX-Redirect"] == "/mcp/alpha"
    changed = {"credential": None, "timeout_seconds": 10}
    assert writes == [("PATCH", "/mcp-servers/alpha", changed, None)]


def test_disable_asks_first_and_names_what_changes(client: TestClient, writes: list[Any]) -> None:
    body = flat(client.get("/mcp/alpha/disable", headers=HX).text)
    moved = client.post("/mcp/alpha/disable", headers=HX)

    assert "Disable alpha?" in body
    assert 'hx-get="/runs/run_3a90f8"' in body
    assert "loses alpha, keeps its rules" in body
    assert "keeps its entry" in body
    assert moved.headers["HX-Redirect"] == "/mcp/alpha"
    assert writes == [("POST", "/mcp-servers/alpha/disable", {}, None)]


def test_a_built_in_server_cannot_be_edited(client: TestClient, writes: list[Any]) -> None:
    body = client.get("/mcp/shell/edit", headers=HX).text

    assert "built-in and cannot change" in body
    assert writes == []


def test_a_server_names_its_policies_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(policy_row(MCPPOL), "name", "alpha-search")
    body = client.get("/mcp/alpha", headers=HX).text

    assert '<div class="run__strong">alpha-search</div>' in body
    assert "unnamed" not in body and f'class="table__id">{MCPPOL}' not in body


@pytest.mark.parametrize(
    ("url", "named"),
    [
        ("https://mcp.example.com/mcp", ""),
        ("https://192.0.2.10:8443/mcp", ""),
        ("http://127.0.0.1:8765/mcp", ""),
        ("http://127.0.0.2:8765/mcp", ""),
        ("http://[::1]:8765/mcp", ""),
        ("http://[::ffff:127.0.0.1]:8765/mcp", ""),
        ("http://mcp.example.com/mcp", ""),
        ("not a url", ""),
        (PLAIN, "192.0.2.10:8765"),
        ("http://192.0.2.10/mcp", "192.0.2.10:80"),
        ("http://[2001:db8::1]:9000/mcp", "[2001:db8::1]:9000"),
    ],
)
def test_only_plain_http_off_loopback_is_warned(url: str, named: str) -> None:
    note = plain_note(url)

    if named:
        assert f"{named} is off loopback" in note and "unencrypted" in note
    else:
        assert note == ""


def test_the_url_field_asks_for_its_warning(client: TestClient) -> None:
    form = client.get("/mcp/_new", headers=HX).text
    warned = client.post("/mcp/_plain", data={"url": PLAIN}, headers=HX).text
    quiet = client.post("/mcp/_plain", data={"url": "http://127.0.0.1:8765/mcp"}, headers=HX).text

    assert 'hx-post="/mcp/_plain"' in form and 'id="plain-http"' in form
    assert "unencrypted" not in form
    assert "192.0.2.10:8765" in warned and "NAOS_AGENT_ALLOWED_UNSECURED_CONNECTIONS" in warned
    assert 'id="plain-http"' in quiet and "unencrypted" not in quiet


def test_a_refused_plain_register_keeps_its_warning(client: TestClient) -> None:
    fields = {"name": "alpha", "url": PLAIN, "timeout": "30", "calls": "60"}
    body = client.post("/mcp/_new", data=fields, headers=HX).text

    assert "Refused: another mcp server already has this name." in body
    assert "192.0.2.10:8765 is off loopback" in body


def test_a_plain_server_registers(client: TestClient, writes: list[Any]) -> None:
    fields = {"name": "delta", "url": PLAIN, "timeout": "20", "calls": "90"}
    moved = client.post("/mcp/_new", data=fields, headers=HX)

    assert moved.headers["HX-Redirect"] == "/mcp/delta"
    assert writes[0][2]["url"] == PLAIN


def test_the_panel_tags_plain_http_and_warns_off_loopback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = stub_api._servers
    monkeypatch.setattr(
        stub_api,
        "_servers",
        lambda: [row | {"url": PLAIN} if row["name"] == "alpha" else row for row in held()],
    )
    plain = flat(client.get("/mcp/alpha", headers=HX).text)
    loopback = flat(client.get("/mcp/beta", headers=HX).text)
    secure = flat(client.get("/mcp/gamma", headers=HX).text)
    edit = flat(client.get("/mcp/alpha/edit", headers=HX).text)

    assert ">plain http<" in plain and "192.0.2.10:8765 is off loopback" in plain
    assert ">plain http<" in loopback and "unencrypted" not in loopback
    assert "plain http" not in secure and "unencrypted" not in secure
    assert "192.0.2.10:8765 is off loopback" in edit
