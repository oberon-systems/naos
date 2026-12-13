import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import stub_api
from fastapi.testclient import TestClient
from stub_api import MODELPOL, POLICIES, PROFILES, WRITES

from naos_web.harness import HARNESSES

HX = {"HX-Request": "true"}
BUILD_SMALL = "prof_7a1c30"
DOCS = "prof_a93e07"
SANDBOX = "prof_91ba35"
NETWORK = "netpol_9a07" + "0" * 28
KEY = "dialog-alpha"


@pytest.fixture(autouse=True)
def writes() -> Iterator[list[Any]]:
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def draft(profile: str, **values: str) -> dict[str, str]:
    base = {
        "key": KEY,
        "profile": profile,
        "cpu": "1",
        "memory_mib": "2048",
        "disk_gib": "20",
        "timeout": "3600",
        "merge": "ask",
        "mounts": "",
        "network": NETWORK,
        "shell": "",
        "mcp": "",
        "model": MODELPOL,
        "image": "auto",
        "runner": "auto",
    }
    return base | values


def test_the_button_opens_the_dialog_in_the_overlay(client: TestClient) -> None:
    body = client.get("/runs").text

    assert 'hx-get="/runs/new"' in body
    assert 'href="/runs/new"' in body


def test_the_profile_step_lists_profiles_with_usage(client: TestClient) -> None:
    body = client.get("/runs/new", headers=HX).text

    assert 'aria-label="New run"' in body
    assert "<!DOCTYPE html>" not in body
    assert "Profiles · 3" in body
    assert "2 cpu · 4096 MiB · 20 GiB · 3600s · ask" in body
    assert re.findall(r'class="choice__usage">([^<]+)<', body) == [
        "1 active",
        "idle",
        "never used",
        "+",
    ]
    assert "Create new profile" in body
    assert re.search(r'name="key" value="[0-9a-f]{32}"', body)


def test_the_search_swaps_only_the_list(client: TestClient) -> None:
    headers = HX | {"HX-Target": "new-run-profiles"}
    body = client.get("/runs/new", params={"q": "DOC"}, headers=headers).text

    assert body.lstrip().startswith('<div id="new-run-profiles">')
    assert "Profiles · 1" in body
    assert DOCS in body and BUILD_SMALL not in body


def test_a_plain_request_gets_the_dialog_inside_the_shell(client: TestClient) -> None:
    body = client.get("/runs/new").text

    assert "<!DOCTYPE html>" in body
    assert 'class="topbar"' in body
    assert 'aria-label="New run"' in body


def test_configure_copies_the_picked_profile(client: TestClient) -> None:
    body = client.post(
        "/runs/new/configure", data={"key": KEY, "profile": BUILD_SMALL}, headers=HX
    ).text

    assert re.search(r'name="cpu"\s+value="2"', body)
    assert re.search(r'name="memory_mib"\s+value="4096"', body)
    assert "field--edited" not in body
    assert "allowlist · 3 hosts" in body
    assert "naos-agents · v1.4.2" in body
    assert "sha256:3f9a\u2026c21e · pinned by digest" in body
    assert "any live runner with a free slot · alpha, beta, gamma" in body
    assert "delta" not in body and "epsilon" not in body
    assert "alpha-token" not in body
    unnamed = "modelpol_7c1\u2026 · alpha-mini"
    assert re.search(rf'<option value="{MODELPOL}"\s*>{unnamed}</option>', body)


def test_configure_names_each_policy_and_lists_the_models(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = next(row for row in POLICIES if row["id"] == MODELPOL)
    monkeypatch.setitem(model, "name", "model_alpha")
    form = {"key": KEY, "profile": DOCS}
    body = client.post("/runs/new/configure", data=form, headers=HX).text

    assert re.search(rf'<option value="{MODELPOL}"\s*selected>model_alpha · alpha-mini<', body)
    hints = re.findall(r'class="field__hint[^"]*">([^<]*)<', body)
    assert "alpha · openai: alpha-mini" in hints
    assert not [hint for hint in hints if "pol_" in hint]


def test_configure_marks_edited_fields_with_the_profile_value(client: TestClient) -> None:
    form = draft(BUILD_SMALL, cpu="4", memory_mib="8192", model="")
    body = client.post("/runs/new/configure", data=form, headers=HX).text

    assert "edited · 2 fields" in body
    assert body.count('class="field field--edited"') == 2
    assert "profile: 2 vCPU" in body
    assert "profile: 4096 MiB" in body


def test_configure_offers_every_agent_and_marks_a_change(client: TestClient) -> None:
    body = client.post("/runs/new/configure", data=draft(DOCS), headers=HX).text
    form = draft(DOCS, harness="claude")
    edited = client.post("/runs/new/configure", data=form, headers=HX).text

    select = body[body.index('name="harness"') :].split("</select>")[0]
    assert re.findall(r'<option value="([^"]*)"\s*(selected)?>([^<]+)<', select) == [
        ("goose", "selected", "Goose"),
        ("claude", "", "Claude Code"),
        ("gemini", "", "Gemini CLI"),
        ("opencode", "", "OpenCode"),
        ("pi", "", "Pi"),
        ("codex", "", "Codex"),
        ("kimi", "", "Kimi Code"),
    ]
    assert "field--edited" not in body
    assert edited.count('class="field field--edited"') == 1
    assert "profile: Goose" in edited
    assert re.search(r'<option value="claude"\s*selected>', edited)


def test_configure_starts_from_the_agent_of_the_profile(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = next(row for row in PROFILES if row["id"] == DOCS)
    monkeypatch.setitem(profile, "spec", profile["spec"] | {"harness": "pi"})
    form = {"key": KEY, "profile": DOCS}
    body = client.post("/runs/new/configure", data=form, headers=HX).text
    review = client.post("/runs/new/review", data=draft(DOCS), headers=HX).text

    assert re.search(r'<option value="pi"\s*selected>', body)
    assert "field--edited" not in body
    assert "Pi \u2192 Goose" in review


def test_review_names_the_agent_and_its_change(client: TestClient) -> None:
    form = draft(DOCS, harness="claude", cpu="4")
    body = client.post("/runs/new/review", data=form, headers=HX).text

    found = re.findall(r"<dt>([^<]+)</dt>\s*<dd>([^<]+)", body)
    facts = [(label, " ".join(value.split())) for label, value in found]
    assert facts[:4] == [
        ("Agent", "Goose \u2192 Claude Code"),
        ("CPU", "1 \u2192 4 vCPU"),
        ("Profile", "docs"),
        ("Agent", "Claude Code"),
    ]
    assert '<input type="hidden" name="harness" value="claude">' in body


def test_an_a2a_policy_in_the_catalog_leaves_the_dialog_working(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    a2a = {
        "id": "a2apol_" + "0" * 32,
        "kind": "a2a",
        "digest": "0" * 64,
        "document": {
            "peers": [{"name": "sandbox", "sandbox": "beta", "skills": ["exec"]}],
            "max_tasks": 4,
        },
        "created_at": 1,
        "profiles": [],
        "runs_open": 0,
        "runs_total": 0,
    }
    monkeypatch.setattr(stub_api, "POLICIES", [*POLICIES, a2a])

    response = client.post("/runs/new/review", data=draft(DOCS, harness="claude"), headers=HX)

    assert response.status_code == 200
    assert "Claude Code" in response.text


@pytest.mark.parametrize(
    ("mode", "name", "path"),
    [("update", "", f"/profiles/{DOCS}"), ("new", "docs-pi", "/profiles")],
)
def test_a_changed_agent_is_saved_as_a_profile(
    client: TestClient, writes: list[Any], mode: str, name: str, path: str
) -> None:
    form = draft(DOCS, harness="pi", mode=mode, name=name)
    client.post("/runs/new", data=form, headers=HX)

    assert writes[0][1] == path
    assert writes[0][2]["spec"]["harness"] == "pi"
    assert writes[1][1].endswith("/runs")


def test_review_locks_update_while_a_run_is_active(client: TestClient) -> None:
    body = client.post("/runs/new/review", data=draft(BUILD_SMALL, cpu="4"), headers=HX).text

    assert "Changes to build-small" in body
    assert "2 \u2192 4 vCPU" in body
    assert "Update build-small is off: #128 is STARTED on it" in body
    assert re.search(r'value="update"\s+disabled', body)
    assert re.search(r'value="new"\s+checked', body)


def test_review_of_an_unedited_profile_saves_nothing(client: TestClient) -> None:
    form = draft(DOCS)
    body = client.post("/runs/new/review", data=form, headers=HX).text

    assert "Save profile" not in body
    assert "The profile is unchanged" in body


def test_review_marks_an_image_picked_automatically(client: TestClient) -> None:
    auto = client.post("/runs/new/review", data=draft(DOCS), headers=HX).text
    pinned = client.post("/runs/new/review", data=draft(DOCS, image="naos-agents"), headers=HX)

    assert "naos-agents \u00b7 v1.4.2" in auto and 'class="dialog__auto">auto<' in auto
    assert "naos-agents \u00b7 v1.4.2" in pinned.text
    assert 'class="dialog__auto"' not in pinned.text


def test_review_refuses_a_value_that_is_not_a_number(client: TestClient) -> None:
    body = client.post("/runs/new/review", data=draft(DOCS, cpu="many"), headers=HX).text

    assert "CPU must be a whole number" in body
    assert "Next: save &amp; run" in body


def test_an_unedited_profile_is_run_without_saving(client: TestClient, writes: list[Any]) -> None:
    response = client.post("/runs/new", data=draft(DOCS), headers=HX)

    assert response.headers["HX-Redirect"] == "/runs"
    ((method, path, body, key),) = writes
    assert (method, path, key) == ("POST", f"/profiles/{DOCS}/runs", KEY)
    assert body == {
        "image": {"id": "naos-agents", "digest": "sha256:3f9a" + "0" * 56 + "c21e"},
        "runner": None,
    }


def test_an_edited_profile_is_updated_then_run(client: TestClient, writes: list[Any]) -> None:
    form = draft(DOCS, cpu="2", mode="update", runner="rnr_4ad907bb")
    client.post("/runs/new", data=form, headers=HX)

    assert [(method, path) for method, path, _, _ in writes] == [
        ("PUT", f"/profiles/{DOCS}"),
        ("POST", f"/profiles/{DOCS}/runs"),
    ]
    assert writes[0][2]["spec"]["runtime"]["cpu"] == 2
    assert writes[1][2]["runner"] == "rnr_4ad907bb"


def test_a_picked_model_policy_reaches_the_profile(client: TestClient, writes: list[Any]) -> None:
    form = draft(SANDBOX, model=MODELPOL, mode="update")
    review = client.post("/runs/new/review", data=form, headers=HX).text
    client.post("/runs/new", data=form, headers=HX)

    assert "none \u2192 modelpol_7c1\u2026 · alpha-mini" in review
    assert writes[0][2]["spec"]["model"] == {"policy": MODELPOL}


def test_configure_marks_a_missing_model_and_shuts_next(client: TestClient) -> None:
    body = client.post(
        "/runs/new/configure", data={"key": KEY, "profile": BUILD_SMALL}, headers=HX
    ).text

    assert re.search(r'<select[^>]*name="model"\s+required>', body)
    assert '<span class="field__error">required · a run needs a model policy</span>' in body
    assert '<button class="button dialog__next" type="submit">' in body


def test_review_refuses_a_run_without_a_model(client: TestClient) -> None:
    body = client.post("/runs/new/review", data=draft(DOCS, model=""), headers=HX).text

    assert "a run needs a model policy" in body
    assert "Next: save &amp; run" in body


def test_a_run_without_a_model_is_never_created(client: TestClient, writes: list[Any]) -> None:
    body = client.post("/runs/new", data=draft(DOCS, model=""), headers=HX).text

    assert "a run needs a model policy" in body
    assert writes == []


def test_save_as_new_creates_a_profile_under_its_name(
    client: TestClient, writes: list[Any]
) -> None:
    form = draft(BUILD_SMALL, cpu="4", mode="new", name="build-small-4cpu")
    client.post("/runs/new", data=form, headers=HX)

    assert writes[0][:2] == ("POST", "/profiles")
    assert writes[0][2]["name"] == "build-small-4cpu"
    assert writes[1][1] == "/profiles/prof_new001/runs"


def test_save_as_new_needs_a_name(client: TestClient, writes: list[Any]) -> None:
    body = client.post("/runs/new", data=draft("", mode="new"), headers=HX).text

    assert "a new profile needs a name" in body
    assert writes == []


def test_a_refused_update_is_shown_and_creates_no_run(
    client: TestClient, writes: list[Any]
) -> None:
    form = draft(BUILD_SMALL, cpu="4", mode="update")
    body = client.post("/runs/new", data=form, headers=HX).text

    assert "Refused: a Run copied from this profile has not ended." in body
    assert [path for _, path, _, _ in writes] == [f"/profiles/{BUILD_SMALL}"]


def test_a_double_submit_sends_one_key(client: TestClient, writes: list[Any]) -> None:
    for _ in range(2):
        client.post("/runs/new", data=draft(DOCS), headers=HX)

    assert {key for _, _, _, key in writes} == {KEY}


def test_a_plain_submit_redirects_to_the_runs(client: TestClient) -> None:
    response = client.post("/runs/new", data=draft(DOCS), follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/runs"


def test_only_a_new_profile_marks_its_name_required(client: TestClient) -> None:
    name = r'<input[^>]*name="name"[^>]*>'
    [fresh] = re.findall(name, client.post("/runs/new/review", data=draft(""), headers=HX).text)
    [kept] = re.findall(
        name, client.post("/runs/new/review", data=draft(DOCS, cpu="4"), headers=HX).text
    )

    assert re.search(r"\srequired\b", fresh)
    assert not re.search(r"\srequired\b", kept)


def test_the_web_names_every_agent_of_the_api() -> None:
    source = Path(__file__).parents[2] / "api/src/naos_api/spec.py"
    values = {
        node.targets[0].id: node.value
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    }
    harness = values["Harness"]

    assert isinstance(harness, ast.Subscript)
    assert ast.literal_eval(harness.slice) == tuple(HARNESSES)


def test_a_sandbox_image_is_not_offered_to_a_run(client: TestClient) -> None:
    sandbox = stub_api.IMAGES[0] | {"id": "naos-sandbox", "created_at": 0, "tags": ["sandbox"]}
    stub_api.IMAGES.insert(0, sandbox)
    try:
        body = client.post("/runs/new/review", data=draft(DOCS), headers=HX).text
    finally:
        stub_api.IMAGES.remove(sandbox)

    assert "naos-sandbox" not in body
    assert "naos-agents · v1.4.2" in body
