import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import stub_api
from conftest import log_in
from fastapi.testclient import TestClient
from stub_api import (
    BROWSER_POLICY,
    BROWSERPOL,
    IMAGES,
    NETPOL,
    POLICIES,
    PROFILES,
    RUNS,
    SANDBOX_IMAGE,
    WRITES,
)

from naos_web.gates import _external
from naos_web.run_mcp import BUILT_IN

HX = {"HX-Request": "true"}
STARTED = "run_9f21c4"
FIELDS = {
    "kind": "browser",
    "name": "browser_beta",
    "image": "naos-sandbox",
    "network": NETPOL,
    "cpu": "2",
    "memory_mib": "2048",
    "disk_gib": "4",
    "call_timeout_seconds": "45",
    "snapshot_kib": "128",
    "screenshot_kib": "512",
}


def flat(body: str) -> str:
    return re.sub(r"\s+", " ", body)


def browsing(run: dict[str, Any]) -> dict[str, Any]:
    return run | {"spec": run["spec"] | {"browser": {"policy": BROWSERPOL}}}


@pytest.fixture(autouse=True)
def catalog(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    monkeypatch.setattr(stub_api, "IMAGES", [*IMAGES, SANDBOX_IMAGE])
    monkeypatch.setattr(stub_api, "POLICIES", [*POLICIES, BROWSER_POLICY])
    monkeypatch.setattr(
        stub_api, "RUNS", [browsing(run) if run["id"] == STARTED else run for run in RUNS]
    )
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def test_the_browser_policy_row_and_document(client: TestClient) -> None:
    listed = flat(client.get("/policies", params={"kind": "browser"}).text)
    shown = flat(client.get(f"/policies/{BROWSERPOL}", headers=HX).text)

    assert "naos-sandbox \u00b7 2 cpu \u00b7 2048 MiB" in listed
    assert "2 cpu \u00b7 2048 MiB \u00b7 30s a call" in listed
    assert "BROWSER VM \u00b7 ROLE BROWSER OF A SANDBOX IMAGE" in shown
    assert "naos-sandbox \u00b7 sha256 cccc\u2026cccc" in shown
    assert "30 s a call \u00b7 256 KiB snapshot \u00b7 512 KiB screenshot" in shown
    assert "browser gate" in shown and "may watch and take over" in shown
    assert "netpol_9a07" in shown and "https only \u00b7 3 hosts" in shown


def test_the_policies_page_counts_and_filters_browsers(client: TestClient) -> None:
    body = flat(client.get("/policies").text)

    assert "a browser VM per Run" in body
    assert 'href="/policies?kind=browser"' in body


def test_the_browser_form_offers_sandbox_images_and_network_policies(
    client: TestClient,
) -> None:
    body = client.get("/policies/new", params={"kind": "browser"}, headers=HX).text

    assert 'value="browser_alpha"' in body or 'value="browser_beta"' in body
    assert '<option value="naos-sandbox"' in body
    assert '<option value="naos-agents"' not in body
    assert f'<option value="{NETPOL}"' in body
    assert "none \u2014 reaches no host" in body
    assert "RUNTIME \u00b7 THE BROWSER VM" in body and "LIMITS \u00b7 PER CALL" in body


def test_the_browser_form_sends_the_digest_and_limits_in_bytes(
    client: TestClient, catalog: list[Any]
) -> None:
    response = client.post("/policies/new", data=FIELDS, headers=HX)

    assert response.headers["HX-Redirect"] == "/policies/browserpol_new001"
    assert catalog[-1][2] == {
        "kind": "browser",
        "name": "browser_beta",
        "document": {
            "image": {"id": "naos-sandbox", "digest": "sha256:" + "c" * 64},
            "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 4},
            "network": {"policy": NETPOL},
            "limits": {
                "call_timeout_seconds": 45,
                "snapshot_bytes": 128 * 1024,
                "screenshot_bytes": 512 * 1024,
            },
        },
    }


def test_a_browser_policy_without_a_network_reaches_no_host(
    client: TestClient, catalog: list[Any]
) -> None:
    client.post("/policies/new", data=FIELDS | {"network": ""}, headers=HX)

    assert catalog[-1][2]["document"]["network"] == {"policy": None}


def test_a_browser_policy_needs_a_sandbox_image_and_whole_numbers(
    client: TestClient, catalog: list[Any]
) -> None:
    agents = client.post("/policies/new", data=FIELDS | {"image": "naos-agents"}, headers=HX)
    typed = client.post("/policies/new", data=FIELDS | {"cpu": "two"}, headers=HX)

    assert "pick a sandbox image" in agents.text
    assert "CPU must be a whole number" in typed.text
    assert catalog == []


def test_new_from_this_maps_a_browser_document_back(client: TestClient) -> None:
    body = client.get(f"/policies/{BROWSERPOL}/new", headers=HX).text

    assert re.search(r'value="naos-sandbox"\s+selected', body)
    assert re.search(rf'value="{NETPOL}"\s+selected', body)
    assert 'name="snapshot_kib"\n                   value="256"' in body
    assert 'name="screenshot_kib"\n                   value="512"' in body


def test_a_profile_and_a_run_pick_a_browser_policy(client: TestClient, catalog: list[Any]) -> None:
    form = client.get("/profiles/new", headers=HX).text
    fields = {
        "mode": "new",
        "name": "browse",
        "cpu": "2",
        "memory_mib": "4096",
        "disk_gib": "20",
        "network": NETPOL,
        "browser": BROWSERPOL,
        "merge": "ask",
        "timeout": "3600",
    }
    client.post("/profiles/new", data=fields, headers=HX)
    run = {
        "key": "dialog-alpha",
        "profile": PROFILES[1]["id"],
        "cpu": "1",
        "memory_mib": "2048",
        "disk_gib": "20",
        "timeout": "3600",
        "merge": "ask",
        "network": NETPOL,
        "model": PROFILES[1]["spec"]["model"]["policy"],
        "browser": BROWSERPOL,
        "image": "auto",
        "runner": "auto",
    }
    dialog = client.post("/runs/new/configure", data=run, headers=HX).text
    review = flat(client.post("/runs/new/review", data=run, headers=HX).text)

    assert "none \u2014 no browser" in form and f'<option value="{BROWSERPOL}"' in form
    assert catalog[-1][2]["spec"]["browser"] == {"policy": BROWSERPOL}
    assert re.search(rf'value="{BROWSERPOL}"\s+selected', dialog)
    assert "Browser" in review and "browser_alpha" in review


def test_a_run_with_a_browser_policy_has_a_browser_tab(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}/browser", headers=HX).text

    assert re.search(rf'run__tab run__tab--active"\s+href="/runs/{STARTED}/browser"', body)
    assert f'data-browser="/runs/{STARTED}/browser/ws"' in body
    assert f"ws /api/v1/runs/{STARTED}/browser" in body
    assert "data-browser-take" in body and "Hand back" in body
    assert "frames are never stored" in body


def test_a_run_without_a_browser_policy_has_no_browser_tab(client: TestClient) -> None:
    other = next(run["id"] for run in RUNS if run["id"] != STARTED)
    tab = client.get(f"/runs/{other}/browser", headers=HX).text
    overview = client.get(f"/runs/{other}", headers=HX).text

    assert "data-browser=" not in tab
    assert f'href="/runs/{other}/browser"' not in overview


def test_only_an_operator_sees_the_browser_tab(anonymous: TestClient) -> None:
    log_in(anonymous, "beta")
    body = anonymous.get(f"/runs/{STARTED}/browser", headers=HX).text

    assert f'href="/runs/{STARTED}/browser"' not in body
    assert "data-browser=" not in body


def test_the_browser_stream_relays_frames_and_the_operator_upstream(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def browser(run_id: str, outbox: "asyncio.Queue[bytes | str]") -> AsyncIterator[Any]:
        yield '{"attached": true, "held": false, "user": null, "mine": false}'
        yield b"\xff\xd8jpeg"
        while True:
            yield await outbox.get()

    monkeypatch.setattr(client.app.state.api, "browser", browser)  # type: ignore[attr-defined]

    with client.websocket_connect(f"/runs/{STARTED}/browser/ws") as websocket:
        assert '"attached": true' in websocket.receive_text()
        assert websocket.receive_bytes() == b"\xff\xd8jpeg"
        websocket.send_text('{"take": true}')
        assert websocket.receive_text() == '{"take": true}'


def test_the_built_in_browser_server_is_served_by_the_runner() -> None:
    assert "browser" in BUILT_IN
    assert not _external("browser")
