import ast
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stub_api import NETPOL, TRAIL_QUERIES, policy_row

from naos_web import events

HX = {"HX-Request": "true"}
Queries = list[dict[str, Any]]
DENIED = f"evt_{41887:032x}"
FORGED = f"evt_{41901:032x}"


@pytest.fixture(autouse=True)
def queries() -> Iterator[Queries]:
    TRAIL_QUERIES.clear()
    yield TRAIL_QUERIES
    TRAIL_QUERIES.clear()


def _facts(body: str) -> dict[str, str]:
    pairs = re.findall(r"<dt>([^<]+)</dt>\s*<dd[^>]*>\s*(?:<a[^>]*>)?([^<]+?)\s*<", body)
    return dict(pairs)


def _events(body: str) -> list[str]:
    return re.findall(r'data-event="(evt_\w+)"', body)


def test_the_tiles_and_the_header_count_the_whole_trail(client: TestClient) -> None:
    body = client.get("/audit", params={"state": "merge"}).text

    numbers = re.findall(r'class="tile__number">([^<]+)<', body)
    assert numbers == ["1 284", "7", "0", "4s"]
    assert "network 5 \u00b7 shell 2" in body
    assert "runner events rejected" in body and "behind the runner log" in body
    assert "1 284 events \u00b7 api and runner \u00b7 up to seq 41 902" in body
    assert 'href="/audit/export"' in body and "live tail" in body


def test_rows_are_newest_first_and_name_run_and_runner(client: TestClient) -> None:
    body = client.get("/audit").text

    assert _events(body)[:3] == [FORGED, f"evt_{41900:032x}", f"evt_{41899:032x}"]
    assert [c for c in re.findall(r"<th>([A-Z]+)</th>", body)] == [
        "TIME",
        "EVENT",
        "ACTOR",
        "SOURCE",
        "RUN",
        "RUNNER",
        "DATA",
    ]
    assert 'class="audit-table__run">#128</div>' in body and ">#126</div>" in body
    assert 'class="audit-table__runner">alpha</div>' in body
    assert "no runner" in body and "no run" in body
    assert "gate decision" in body and "runner health" in body and "vm lifecycle" in body
    assert "https registry.example.com \u00b7 rule no rule matched" in body


def test_a_forged_row_is_refused_and_never_shown(client: TestClient) -> None:
    body = client.get("/audit").text

    assert "unknown event" in body
    assert "refused: unexpected field token" in body
    assert "refused: unknown event" in body
    assert "audit-table__row--refused" in body
    assert "secret-alpha-value" not in body and "rm -rf" not in body


def test_a_row_opens_its_popup(client: TestClient) -> None:
    body = client.get("/audit").text

    assert f'hx-get="/audit/{DENIED}"' in body
    assert 'hx-target="#overlay"' in body
    assert "audit-detail" not in body and 'class="split"' not in body


def test_a_denial_popup_names_its_run_and_policy(client: TestClient) -> None:
    body = client.get(f"/audit/{DENIED}", headers=HX).text

    facts = _facts(body)
    assert facts["protocol"] == "https"
    assert facts["host"] == "registry.example.com"
    assert facts["rule"] == "no rule matched"
    assert facts["Reached the API"] == "4s after the runner wrote it"
    assert facts["Run"] == "run_9f21c4 \u00b7 #128"
    assert facts["VM"] == "vm_7f3a91"
    assert facts["Runner"] == "rnr_8c1f42 \u00b7 alpha"
    assert facts["Seq"] == "41 887"
    assert facts["Gate"] == "network"
    assert facts["Policy"].startswith("netpol_9a07")
    assert "allows protocol, host, rule and reason" in body
    assert "the Run keeps going" in body
    assert '<span class="run__mono">seq 41 887</span>' in body
    assert "<span>gate decision</span>" in body and "<span>run #128 on alpha</span>" in body
    assert f'data-copy="{DENIED}"' in body
    assert f'hx-get="/audit/{DENIED}/logs"' in body
    assert 'hx-get="/runs/run_9f21c4"' in body and 'hx-target="#overlay">run_9f21c4' in body
    assert 'hx-get="/runners/rnr_8c1f42aa"' in body and 'hx-target="#overlay">rnr_8c1f42 ' in body
    assert f'hx-get="/policies/netpol_9a07{"0" * 28}"' in body
    assert "<html" not in body


def test_the_logs_tab_is_the_run_timeline_inside_the_popup(client: TestClient) -> None:
    body = client.get(f"/audit/{DENIED}/logs", headers=HX).text

    assert "timeline of run #128 \u00b7 10 entries" in body
    assert "Audit entries are append-only" in body
    assert "private.example.com" in body
    assert "refused: unknown event" in body
    assert "rm -rf" not in body and "secret-alpha-value" not in body
    assert 'href="/runs' not in body


def test_an_event_link_opens_the_popup_over_the_trail(client: TestClient) -> None:
    body = client.get(f"/audit/{DENIED}").text

    assert "<html" in body and "tile__number" in body
    assert 'class="panel panel--run panel--audit"' in body


def test_a_refused_event_says_so_and_shows_nothing(client: TestClient) -> None:
    body = client.get(f"/audit/{FORGED}", headers=HX).text

    assert ">REFUSED</span>" in body
    assert "refused: unexpected field token" in body
    assert "secret-alpha-value" not in body


def test_an_api_event_reached_the_api_itself(client: TestClient) -> None:
    body = client.get(f"/audit/evt_{41899:032x}", headers=HX).text

    facts = _facts(body)
    assert facts["Reached the API"] == "written by the API"
    assert facts["Run"] == "\u2014"
    assert facts["lease_id"] == "lease_7fe201"
    assert "Gate" not in facts
    assert f'hx-get="/audit/evt_{41899:032x}/logs"' in body


def test_an_unknown_event_is_a_notice(client: TestClient) -> None:
    body = client.get(f"/audit/evt_{0:032x}", headers=HX).text

    assert 'class="notice">Not found:' in body


def test_a_filter_asks_the_api_for_its_events(client: TestClient, queries: Queries) -> None:
    body = client.get("/audit", params={"state": "gates"}, headers=HX).text

    asked = queries[-1]["event"]
    assert "network_denied" in asked and "mcp_call" in asked and "run_created" not in asked
    assert _events(body) == [f"evt_{41890:032x}", DENIED]
    assert "tile__number" not in body


def test_search_narrows_by_run_runner_or_event(client: TestClient, queries: Queries) -> None:
    by_run = client.get("/audit", params={"q": "run_5be317"}, headers=HX).text
    assert queries[-1]["run_id"] == "run_5be317"
    assert _events(by_run) == [f"evt_{41897:032x}", f"evt_{41895:032x}"]

    by_event = client.get("/audit", params={"q": "vm_created"}, headers=HX).text
    assert _events(by_event) == [f"evt_{41882:032x}"]

    by_runner = client.get("/audit", params={"q": "rnr_91ba35dd"}, headers=HX).text
    assert "rnr_91ba35dd" in by_runner


def test_an_event_outside_the_filter_matches_nothing(client: TestClient, queries: Queries) -> None:
    body = client.get("/audit", params={"state": "merge", "q": "vm_created"}, headers=HX).text

    assert "no event matches" in body
    assert queries == []


def test_the_tail_adds_only_newer_rows(client: TestClient) -> None:
    response = client.get("/audit/tail", params={"after": 41897}, headers=HX)

    assert _events(response.text) == [FORGED, f"evt_{41900:032x}", f"evt_{41899:032x}"]
    assert re.search(
        r'id="audit-after"\s+name="after"\s+value="41901"\s+hx-swap-oob="true"', response.text
    )
    assert "secret-alpha-value" not in response.text
    assert client.get("/audit/tail", params={"after": 41901}, headers=HX).status_code == 204


def test_the_tail_keeps_the_filter(client: TestClient) -> None:
    response = client.get("/audit/tail", params={"after": 0, "state": "merge"}, headers=HX)

    assert _events(response.text) == [f"evt_{41897:032x}", f"evt_{41895:032x}"]


def test_export_is_the_filtered_trail(client: TestClient) -> None:
    response = client.get("/audit/export", params={"state": "gates"})

    assert response.headers["content-disposition"] == 'attachment; filename="audit.json"'
    assert [row["event"] for row in json.loads(response.text)] == [
        "shell_allowed",
        "network_denied",
    ]


def test_an_unreachable_api_is_named(offline: TestClient) -> None:
    body = offline.get("/audit").text

    assert "the api did not answer" in body


def test_a_denial_popup_names_a_named_policy(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(policy_row(NETPOL), "name", "network_alpha")

    assert _facts(client.get(f"/audit/{DENIED}", headers=HX).text)["Policy"] == "network_alpha"


def _api_events() -> dict[str, frozenset[str]]:
    source = Path(__file__).parents[2] / "api/src/naos_api/audit.py"
    for node in ast.parse(source.read_text()).body:
        target = getattr(node, "target", None)
        if isinstance(node, ast.AnnAssign) and getattr(target, "id", "") == "API_EVENTS":
            assert isinstance(node.value, ast.Dict)
            found: dict[str, frozenset[str]] = {}
            for key, value in zip(node.value.keys, node.value.values, strict=True):
                assert isinstance(key, ast.Constant) and isinstance(value, ast.Call)
                assert isinstance(key.value, str)
                found[key.value] = frozenset(*(ast.literal_eval(arg) for arg in value.args))
            return found
    raise AssertionError("API_EVENTS not found")


def test_every_api_event_has_a_web_schema_with_its_fields() -> None:
    api = _api_events()

    assert set(api) == set(events.API)
    for name, fields in api.items():
        assert set(events.API[name].fields) == fields, name


def test_a_changed_mount_shows_both_paths() -> None:
    schema = events.API["secret_mount_changed"]
    data = {"name": "alpha-token", "from": None, "to": "/run/secrets/alpha"}

    assert all(check(data[name]) for name, check in schema.fields.items())
    assert schema.detail({"data": data}) == (
        "alpha-token \u00b7 not mounted \u2192 /run/secrets/alpha"
    )
    assert not schema.fields["to"](1)


def test_an_a2a_task_shows_its_peer_skill_and_end() -> None:
    ended = events.RUNNER["a2a_task_ended"]
    data = {"peer": "sandbox", "skill": "exec", "task": "a2a_00", "state": "TASK_STATE_FAILED"}

    assert all(check(data[name]) for name, check in ended.fields.items())
    assert ended.detail({"data": data}) == "sandbox/exec \u00b7 failed"
    assert ended.error(data)
    assert not ended.error(data | {"state": "TASK_STATE_COMPLETED"})


def _runner_events() -> set[str]:
    source = Path(__file__).parents[2] / "api/src/naos_api/audit.py"
    for node in ast.parse(source.read_text()).body:
        target = getattr(node, "target", None)
        if isinstance(node, ast.AnnAssign) and getattr(target, "id", "") == "RUNNER_EVENTS":
            assert isinstance(node.value, ast.Dict)
            return {str(ast.literal_eval(key)) for key in node.value.keys if key is not None}
    raise AssertionError("RUNNER_EVENTS not found")


def test_every_runner_event_has_a_web_schema() -> None:
    assert _runner_events() == set(events.RUNNER)


@pytest.mark.parametrize(
    ("event", "scope"),
    [
        ("secret_mount_changed", "changes"),
        ("secret_rotated", "changes"),
        ("credentials_issued", "issued"),
        ("secret_mounted", "issued"),
        ("secret_read", "reads"),
        ("secret_file_read", "reads"),
    ],
)
def test_a_secret_event_is_in_one_scope(event: str, scope: str) -> None:
    scopes = [name for name, _ in events.SECRET_SCOPES if name != "all"]

    assert [s for s in scopes if events._in_secret_scope({"event": event}, s)] == [scope]


@pytest.mark.parametrize(
    ("row", "shown"),
    [
        ({"actor": "operator", "user": "alpha"}, "alpha"),
        ({"actor": "operator", "user": None}, "operator"),
        ({"actor": "operator", "user": "<b>alpha</b>"}, "operator"),
        ({"actor": "system", "user": "alpha"}, "system"),
        ({"actor": "runner", "runner_id": "rnr_8c1f42aa"}, "runner:alpha"),
        ({"actor": "intruder"}, "unknown"),
    ],
)
def test_an_operator_event_is_shown_under_the_user_who_made_it(
    row: dict[str, Any], shown: str
) -> None:
    assert events.actor(row, {"rnr_8c1f42aa": "alpha"}) == shown
