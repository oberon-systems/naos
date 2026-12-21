import re
from collections.abc import Iterator
from typing import Any

import pytest
import stub_api
from fastapi.testclient import TestClient
from stub_api import (
    A2A_POLICY,
    A2APOL,
    BRANCH_KEY,
    IMAGES,
    NETPOL,
    POLICIES,
    PROFILES,
    SANDBOX_IMAGE,
    SBXPROF,
    WRITES,
)

HX = {"HX-Request": "true"}
RUNNER = "rnr_8c1f42aa"
FORM = {
    "name": "gamma",
    "image": "naos-sandbox",
    "recipe": "apt-get install -y docker.io\r\necho ready\r\n",
    "cpu": "2",
    "memory_mib": "2048",
    "disk_gib": "10",
    "build": NETPOL,
    "run": "",
    "job_timeout_seconds": "3600",
    "max_jobs": "4",
    "output_bytes": "262144",
}


def flat(body: str) -> str:
    return re.sub(r"\s+", " ", body)


@pytest.fixture(autouse=True)
def catalog(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    monkeypatch.setattr(stub_api, "IMAGES", [*IMAGES, SANDBOX_IMAGE])
    monkeypatch.setattr(stub_api, "POLICIES", [*POLICIES, A2A_POLICY])
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def test_the_nav_places_sandboxes_after_profiles(client: TestClient) -> None:
    body = client.get("/sandboxes").text

    nav = re.findall(r'class="nav__item[^"]*"\s+href="(/[a-z]+)"', body)
    assert nav[nav.index("/profiles") + 1] == "/sandboxes"
    assert re.search(r'nav__item--active"\s+href="/sandboxes"', body)


def test_the_list_shows_profiles_branches_and_tiles(client: TestClient) -> None:
    body = flat(client.get("/sandboxes").text)

    assert re.findall(r'class="tile__number">([^<]+)<', body) == ["1", "1", "1", "1.2 GiB"]
    assert "1 sandbox profile · 2 branches on 1 runner" in body
    assert "naos-sandbox · v0.1.0" in body
    assert "sha256:9f3c\u2026a1e2" in body and "2 lines · runs as root" in body
    assert f"build · {NETPOL}" in body and "run · none" in body
    assert "1 ready, 1 failed" in body and "used 4m ago" in body
    assert ">READY<" in body and ">FAILED<" in body and "exit 1" in body
    assert body.count(">Delete</a>") == 2
    assert f'href="/sandboxes/branches/{RUNNER}/{BRANCH_KEY}/delete"' in body


def test_filters_narrow_each_table(client: TestClient) -> None:
    unused = client.get("/sandboxes", params={"state": "unused"}).text
    failed = flat(client.get("/sandboxes", params={"branches": "failed"}).text)

    assert "no sandbox profile matches" in unused
    assert ">FAILED<" in failed and ">READY<" not in failed
    assert 'href="/sandboxes?state=used&amp;branches=failed"' in failed


def test_the_form_offers_only_sandbox_images_and_network_policies(client: TestClient) -> None:
    body = client.get("/sandboxes/new", headers=HX).text

    assert '<option value="naos-sandbox"' in body
    assert '<option value="naos-agents"' not in body
    assert f'<option value="{NETPOL}"' in body
    assert "none \u2014 no egress" in body
    assert "a shell script run as root once per branch" in body


def test_a_new_profile_sends_its_spec_and_opens(client: TestClient, catalog: list[Any]) -> None:
    response = client.post("/sandboxes/new", data=FORM, headers=HX)

    assert response.headers["HX-Redirect"] == "/sandboxes/sbxprof_" + "1" * 32
    method, path, body, _ = catalog[-1]
    assert (method, path, body["name"]) == ("POST", "/sandbox-profiles", "gamma")
    assert body["spec"] == {
        "image": {"id": "naos-sandbox", "digest": "sha256:" + "c" * 64},
        "recipe": "apt-get install -y docker.io\necho ready\n",
        "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 10},
        "network": {"build": {"policy": NETPOL}, "run": {"policy": None}},
        "limits": {"job_timeout_seconds": 3600, "max_jobs": 4, "output_bytes": 262144},
    }


def test_a_profile_needs_a_sandbox_image(client: TestClient, catalog: list[Any]) -> None:
    body = client.post("/sandboxes/new", data=FORM | {"image": "naos-agents"}, headers=HX).text

    assert "pick a sandbox image" in body
    assert catalog == []


def test_a_refused_profile_keeps_what_was_typed(client: TestClient) -> None:
    body = client.post("/sandboxes/new", data=FORM | {"name": "beta"}, headers=HX).text

    assert "a sandbox profile of this name already exists" in body
    assert "apt-get install -y docker.io" in body


def test_the_panel_shows_the_recipe_policies_and_branches(client: TestClient) -> None:
    body = flat(client.get(f"/sandboxes/{SBXPROF}", headers=HX).text)

    assert "echo ready &gt; /etc/naos-branch" in body
    assert "RECIPE · SHA256:9F3C\u2026A1E2" in body
    assert "a2a_beta" in body and "2 skills" in body
    assert "named by a2a_beta" in body
    assert ">READY<" in body and "1.2 GiB · used 4m ago" in body
    assert "3600s · 1h" in body and "256 KiB per job" in body


def test_edit_fills_the_form_and_sends_the_spec(client: TestClient, catalog: list[Any]) -> None:
    form = client.get(f"/sandboxes/{SBXPROF}/edit", headers=HX).text
    response = client.post(f"/sandboxes/{SBXPROF}/edit", data=FORM, headers=HX)

    assert "apt-get install -y docker.io\necho ready &gt; /etc/naos-branch" in form
    assert 'name="name"' in form and "readonly" in form
    assert response.headers["HX-Redirect"] == f"/sandboxes/{SBXPROF}"
    assert catalog[-1][:2] == ("PUT", f"/sandbox-profiles/{SBXPROF}")


def test_a_named_profile_is_refused_before_and_on_delete(client: TestClient) -> None:
    asked = flat(client.get(f"/sandboxes/{SBXPROF}/delete", headers=HX).text)
    posted = flat(client.post(f"/sandboxes/{SBXPROF}/delete", headers=HX).text)

    assert "beta cannot be deleted" in asked
    assert "Refused: a2a policy a2a_beta names this sandbox profile" in asked
    assert "beta cannot be deleted" in posted


def test_a_branch_delete_shows_its_log_and_deletes_it(
    client: TestClient, catalog: list[Any]
) -> None:
    failed = "5be0" + "0" * 60
    asked = flat(client.get(f"/sandboxes/branches/{RUNNER}/{failed}/delete", headers=HX).text)
    response = client.post(f"/sandboxes/branches/{RUNNER}/{failed}/delete", headers=HX)

    assert "Delete branch beta on alpha?" in asked
    assert "E: Unable to locate package docker.io" in asked
    assert response.headers["HX-Redirect"] == "/sandboxes"
    assert catalog[-1][:2] == ("DELETE", f"/sandbox-branches/{RUNNER}/{failed}")


def test_a_branch_path_with_a_bad_key_is_not_found(client: TestClient) -> None:
    assert client.get(f"/sandboxes/branches/{RUNNER}/xyz/delete").status_code == 422


def test_the_a2a_policy_row_and_document(client: TestClient) -> None:
    listed = flat(client.get("/policies", params={"kind": "a2a"}).text)
    shown = flat(client.get(f"/policies/{A2APOL}", headers=HX).text)

    assert "sandbox \u2192 beta · exec, read_file" in listed
    assert "max 4 tasks open" in listed
    assert "PEER sandbox \u2192 beta · SKILLS · 2 OF 4" in shown
    assert "a2a gate" in shown and "4 open at once" in shown
    assert "not granted" in shown


def test_the_a2a_form_offers_sandbox_profiles_and_sends_a_peer(
    client: TestClient, catalog: list[Any]
) -> None:
    form = client.get("/policies/new", params={"kind": "a2a"}, headers=HX).text
    fields = {
        "kind": "a2a",
        "name": "a2a_gamma",
        "peer": "sandbox",
        "sandbox": "beta",
        "skill.exec": "on",
        "skill.http": "on",
        "max_tasks": "2",
    }
    response = client.post("/policies/new", data=fields, headers=HX)

    assert '<option value="beta"' in form and "beta · naos-sandbox" in form
    assert 'name="skill.reset"' in form and "SKILLS · 4 SELECTED" in form
    assert response.headers["HX-Redirect"] == "/policies/a2apol_new001"
    assert catalog[-1][2]["document"] == {
        "peers": [{"name": "sandbox", "sandbox": "beta", "skills": ["exec", "http"]}],
        "max_tasks": 2,
    }


def test_an_a2a_policy_needs_a_sandbox_and_a_peer_name(
    client: TestClient, catalog: list[Any]
) -> None:
    fields = {"kind": "a2a", "name": "a2a_gamma", "peer": "Sandbox", "max_tasks": "2"}
    unpicked = client.post("/policies/new", data=fields, headers=HX).text
    misnamed = client.post("/policies/new", data=fields | {"sandbox": "beta"}, headers=HX).text

    assert "pick a sandbox profile, add a peer or serve the agent" in unpicked
    assert "a peer name is 1-32 lowercase letters" in misnamed
    assert catalog == []


def test_new_from_this_maps_an_a2a_document_back(client: TestClient) -> None:
    body = client.get(f"/policies/{A2APOL}/new", headers=HX).text

    assert re.search(r'name="skill\.exec"\s+checked', body)
    assert not re.search(r'name="skill\.reset"\s+checked', body)
    assert re.search(r'value="beta"\s+selected', body)


def test_a_profile_picks_an_a2a_policy(client: TestClient, catalog: list[Any]) -> None:
    form = client.get("/profiles/new", headers=HX).text
    fields = {
        "mode": "new",
        "name": "build-sandboxed",
        "cpu": "2",
        "memory_mib": "4096",
        "disk_gib": "20",
        "network": NETPOL,
        "a2a": A2APOL,
        "merge": "ask",
        "timeout": "3600",
    }
    client.post("/profiles/new", data=fields, headers=HX)

    assert "none \u2014 no sandbox" in form and f'<option value="{A2APOL}"' in form
    assert catalog[-1][2]["spec"]["a2a"] == {"policy": A2APOL}


def test_a_profile_without_an_a2a_key_reads_as_closed(client: TestClient) -> None:
    body = flat(client.get(f"/profiles/{PROFILES[0]['id']}", headers=HX).text)

    assert "none \u2014 no sandbox" in body
    assert "a2a" not in PROFILES[0]["spec"]


def test_the_run_dialog_carries_the_a2a_policy(client: TestClient) -> None:
    form = {
        "key": "dialog-alpha",
        "profile": PROFILES[1]["id"],
        "cpu": "1",
        "memory_mib": "2048",
        "disk_gib": "20",
        "timeout": "3600",
        "merge": "ask",
        "network": NETPOL,
        "model": PROFILES[1]["spec"]["model"]["policy"],
        "a2a": A2APOL,
        "image": "auto",
        "runner": "auto",
    }
    body = client.post("/runs/new/configure", data=form, headers=HX).text
    review = flat(client.post("/runs/new/review", data=form, headers=HX).text)

    assert re.search(rf'value="{A2APOL}"\s+selected', body)
    assert "A2A" in review and "a2a_beta" in review
