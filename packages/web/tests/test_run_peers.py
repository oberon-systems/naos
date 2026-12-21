import re
from collections.abc import Iterator
from typing import Any

import pytest
import stub_api
from fastapi.testclient import TestClient
from stub_api import A2A_POLICY, A2APOL, NOW, POLICIES, RUNS, WRITES, run

HX = {"HX-Request": "true"}
SERVING = "a2apol_5e2a" + "0" * 28
SERVING_POLICY = A2A_POLICY | {
    "id": SERVING,
    "name": "a2a_gamma",
    "document": {
        "peers": [{"name": "tester", "run": "tester"}],
        "max_tasks": 4,
        "serve": {
            "name": "reviewer",
            "accept": [A2APOL],
            "max_tasks": 2,
            "task_timeout_seconds": 300,
        },
    },
}
FORM = {
    "kind": "a2a",
    "name": "a2a_delta",
    "peer": "sandbox",
    "sandbox": "",
    "max_tasks": "4",
    "runs.0.name": "tester",
    "runs.0.run": "tester",
    "serve_name": "reviewer",
    f"accept.{A2APOL}": "on",
    "serve_tasks": "2",
    "serve_timeout": "300",
}


def flat(body: str) -> str:
    return re.sub(r"\s+", " ", body)


@pytest.fixture(autouse=True)
def catalog(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    monkeypatch.setattr(stub_api, "POLICIES", [*POLICIES, A2A_POLICY, SERVING_POLICY])
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def test_the_form_sends_a_run_peer_and_a_serve(client: TestClient, catalog: list[Any]) -> None:
    form = flat(client.get("/policies/new", params={"kind": "a2a"}, headers=HX).text)
    response = client.post("/policies/new", data=FORM, headers=HX)

    assert "RUN PEERS \u00b7 0 OF 8" in form and "+ Add run peer" in form
    assert f'name="accept.{A2APOL}"' in form and "<code>a2a_beta</code>" in form
    assert response.headers["HX-Redirect"] == "/policies/a2apol_new001"
    assert catalog[-1][2]["document"] == {
        "peers": [{"name": "tester", "run": "tester"}],
        "max_tasks": 4,
        "serve": {
            "name": "reviewer",
            "accept": [A2APOL],
            "max_tasks": 2,
            "task_timeout_seconds": 300,
        },
    }


def test_a_serve_alone_is_a_policy_but_needs_a_caller(
    client: TestClient, catalog: list[Any]
) -> None:
    alone = {key: value for key, value in FORM.items() if not key.startswith("runs.")}
    sent = client.post("/policies/new", data=alone, headers=HX)
    callerless = {key: value for key, value in alone.items() if not key.startswith("accept.")}
    refused = client.post("/policies/new", data=callerless, headers=HX).text
    unnamed = client.post("/policies/new", data=FORM | {"runs.0.run": ""}, headers=HX).text

    assert catalog[0][2]["document"]["peers"] == []
    assert sent.headers["HX-Redirect"] == "/policies/a2apol_new001"
    assert "pick the a2a policies whose Runs may hand it a task" in refused
    assert "name what each run peer serves" in unnamed
    assert len(catalog) == 1


def test_remote_agents_and_run_peers_share_the_peer_limit(client: TestClient) -> None:
    peers = {f"agents.{index}.name": f"p{index}" for index in range(4)}
    peers |= {f"runs.{index}.name": f"r{index}" for index in range(4)}
    body = client.post("/policies/new", data=FORM | peers | {"step": "add:runs"}, headers=HX).text

    assert "RUN PEERS \u00b7 4 OF 8" in body
    assert "+ Add run peer" not in body and "+ Add remote agent" not in body


def test_new_from_this_maps_a_serve_back(client: TestClient) -> None:
    body = client.get(f"/policies/{SERVING}/new", headers=HX).text

    assert re.search(r'name="serve_name"\s+value="reviewer"', body)
    assert re.search(rf'name="accept\.{A2APOL}"\s+checked', body)
    assert re.search(r'name="runs\.0\.run"\s+value="tester"', body)
    assert re.search(r'name="serve_timeout"\s+value="300"', body)


def test_the_policy_shows_what_it_serves_and_its_run_peers(client: TestClient) -> None:
    listed = flat(client.get("/policies", params={"kind": "a2a"}).text)
    shown = flat(client.get(f"/policies/{SERVING}", headers=HX).text)

    assert "tester \u2192 run tester \u00b7 serves reviewer" in listed
    assert "serves reviewer \u00b7 max 4 tasks open" in listed
    assert "SERVES \u00b7 reviewer" in shown and "a2a_beta" in shown
    assert "300 s" in shown and "untrusted input" in shown
    assert "PEER tester \u2192 run tester" in shown


def test_the_run_shows_what_it_serves_and_its_tasks(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving = run(140, "run_5b7e21", "STARTED", policies={"a2a": {"policy": SERVING}})
    monkeypatch.setattr(stub_api, "RUNS", [*RUNS, serving])
    tasks = [
        {
            "id": "a2atask_" + "1" * 32,
            "sent": False,
            "peer": "rev",
            "served": "reviewer",
            "run_id": "run_9f21c4",
            "serving_run_id": "run_5b7e21",
            "state": "completed",
            "created_at": NOW - 60,
            "ended_at": NOW - 30,
        }
    ]
    held = {
        "policy_id": SERVING,
        "serve": SERVING_POLICY["document"]["serve"],
        "peers": [{"name": "tester", "run": "tester"}],
        "tasks": tasks,
    }
    monkeypatch.setattr(stub_api, "RUN_A2A", {"run_5b7e21": held})
    body = flat(client.get("/runs/run_5b7e21", headers=HX).text)
    plain = flat(client.get("/runs/run_9f21c4", headers=HX).text)

    assert "A2A \u00b7 serves reviewer" in body and "1 caller policy" in body
    assert "2 at once \u00b7 300 s a task" in body and "tester \u2192 tester" in body
    assert "served as" in body and "COMPLETED" in body
    assert 'hx-get="/runs/run_9f21c4"' in body
    assert "A2A \u00b7 " not in plain
