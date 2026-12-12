import re
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import stub_api
from fastapi.testclient import TestClient
from stub_api import MCPPOL, MODELPOL, POLICIES, RUNS, WRITES, policy_row

from naos_web.client import detail_of

STARTED = "run_9f21c4"
PENDING = "run_3a90f8"
FAILED = "run_1e0c6b"
HX = {"HX-Request": "true"}


@pytest.fixture(autouse=True)
def writes() -> Iterator[list[tuple[str, str, dict[str, object], str | None]]]:
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def _facts(body: str) -> dict[str, str]:
    pairs = re.findall(r"<dt>([^<]+)</dt>\s*<dd[^>]*>([^<]+)</dd>", body)
    return {label: value.strip() for label, value in pairs}


def test_every_run_row_opens_the_overlay(client: TestClient) -> None:
    body = client.get("/runs").text

    opened = set(re.findall(r'<tr class="runs-table__row"[^>]*hx-get="/runs/(run_\w+)"', body))
    assert opened == {row["id"] for row in RUNS}
    assert re.search(r'hx-get="/runs/run_0d4492/changes"\s+hx-target="#overlay">Diff</a>', body)
    assert 'href="/runs/run_1e0c6b/logs">Logs</a>' in body


def test_the_overlay_reads_the_run(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}", headers=HX).text

    assert "Run #128</h2>" in body
    assert ">STARTED</span>" in body
    assert "started 2m ago" in body
    assert "00:02:14" in body
    for tab in ("Overview", "Terminal", "Logs &amp; Audit"):
        assert f">{tab}</a>" in body
    facts = _facts(body)
    assert facts["State"] == "STARTED \u00b7 claimed by alpha"
    assert facts["Image"] == "naos-agents \u00b7 ab12cd34ef56"
    assert facts["Profile"] == "build-small \u00b7 2 vCPU \u00b7 2 GiB"
    assert facts["Attempt"] == "\u2014"


def test_the_policy_card_reads_the_run_spec(client: TestClient) -> None:
    facts = _facts(client.get(f"/runs/{STARTED}", headers=HX).text)

    assert facts["Merge policy"] == "ask \u00b7 manual approval"
    assert facts["Timeouts"] == "run 1h \u00b7 idle \u2014"
    assert facts["Network egress"] == "allowlist \u00b7 3 hosts"
    assert facts["Secrets"] == "1 bound \u00b7 never logged"
    assert facts["Model"] == "1 provider \u00b7 1 model"
    assert facts["Lease fencing"] == "on \u00b7 60s ttl"
    for gap in ("Approvals", "Artifacts"):
        assert facts[gap] == "\u2014"


def test_a_run_without_policies_says_so(client: TestClient) -> None:
    facts = _facts(client.get(f"/runs/{PENDING}", headers=HX).text)

    assert facts["Network egress"] == "no policy"
    assert facts["Secrets"] == "none bound"
    assert facts["Model"] == "no policy"
    assert facts["Lease fencing"] == "off \u00b7 no lease held"


def test_the_model_card_follows_the_budget(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}", headers=HX).text
    facts = _facts(body)

    assert facts["Calls"] == "14 \u00b7 2 refused"
    assert facts["Input tokens"] == "64 000 of 100 000 \u00b7 64%"
    assert facts["Output tokens"] == "9 800 of 10 000 \u00b7 98%"
    assert 'model__meter--green"' in body and 'model__meter--amber"' in body
    assert 'style="width: 98%"' in body
    assert "Providers \u00b7 1" in body and ">openai</code>" in body
    assert "token budget spent" in body and "model outside the policy" in body
    assert "unknown / beta-max" in body


def test_the_model_card_opens_what_it_names(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}", headers=HX).text

    assert body.count(f'hx-get="/policies/{MODELPOL}"') == 2
    assert 'hx-get="/secrets/alpha-key"' in body
    assert f'hx-get="/audit/evt_{"b" * 32}"' in body


def test_a_run_without_a_model_policy_has_no_model_card(client: TestClient) -> None:
    body = client.get(f"/runs/{PENDING}", headers=HX).text

    assert "Last refusals" not in body and "model__split" not in body


def test_a_short_panel_keeps_every_card_its_height() -> None:
    css = (Path(__file__).parents[1] / "src/naos_web/static/naos.css").read_text()
    body = re.search(r"\.run__body \{([^}]*)\}", css)

    assert body and "grid-auto-rows: max-content;" in body.group(1)


def test_the_runner_card_reads_where_the_runner_is(client: TestClient) -> None:
    facts = _facts(client.get(f"/runs/{STARTED}", headers=HX).text)

    assert facts["Host"] == "alpha-01.example.com"
    assert facts["Address"] == "192.0.2.11"
    assert facts["Token"] == "rotates in 11h 42m"  # noqa: S105  a rotation window, not a secret


def test_the_runner_card_opens_the_runner(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}", headers=HX).text

    assert 'hx-get="/runners/rnr_8c1f42aa"' in body
    assert "2 / 2 slots" in body
    assert "lease 52s of 60s \u00b7 renewed on every heartbeat" in body
    assert _facts(body)["Heartbeat"] == "2s ago"


def test_the_lifecycle_marks_done_current_and_future(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}", headers=HX).text

    steps = re.findall(
        r'timeline__step--(\w+)">\s*<span class="timeline__dot"></span>\s*'
        r'<span class="timeline__name">(\w+)</span>',
        body,
    )
    assert steps == [
        ("done", "PENDING"),
        ("done", "STARTING"),
        ("current", "STARTED"),
        ("future", "STOPPING"),
        ("future", "COLLECTING"),
        ("future", "WAITING_MERGE"),
        ("future", "COMPLETED"),
    ]


def test_a_failed_run_ends_its_lifecycle_on_the_failure(client: TestClient) -> None:
    body = client.get(f"/runs/{FAILED}", headers=HX).text

    assert re.findall(r'timeline__step--(\w+)"', body) == ["exit"]
    assert ">FAILED</span>" in body


def test_only_a_stoppable_run_offers_stop_and_it_asks_first(client: TestClient) -> None:
    started = client.get(f"/runs/{STARTED}", headers=HX).text
    failed = client.get(f"/runs/{FAILED}", headers=HX).text

    assert 'hx-get="/runs/run_9f21c4/stop"' in started
    assert "hx-confirm" not in started
    assert 'hx-get="/runs/run_1e0c6b/stop"' not in failed
    assert "Rerun</a>" in failed


def test_the_stop_confirm_asks_before_it_posts(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}/stop", headers=HX).text

    assert "Stop run?</h2>" in body
    assert f"Are you sure you want to stop {STARTED}?" in body
    assert f'hx-post="/runs/{STARTED}/stop"' in body
    assert re.search(r'class="button button--danger"\s+type="submit">Yes', body)
    assert f'href="/runs/{STARTED}"' in body
    assert ">No</a>" in body


def test_only_a_finished_run_offers_delete(client: TestClient) -> None:
    started = client.get(f"/runs/{STARTED}", headers=HX).text
    failed = client.get(f"/runs/{FAILED}", headers=HX).text

    assert f"/runs/{STARTED}/delete" not in started
    assert re.search(
        rf'class="button button--outline-danger"\s+href="/runs/{FAILED}/delete"\s+'
        rf'hx-get="/runs/{FAILED}/delete"\s+hx-target="#overlay">Delete</a>',
        failed,
    )
    assert "Stop run</a>" not in failed


def test_the_delete_confirm_asks_before_it_posts(client: TestClient) -> None:
    body = client.get(f"/runs/{FAILED}/delete", headers=HX).text

    assert "Delete run?</h2>" in body
    assert "Delete run #122 for good?" in body
    assert "The audit keeps its events." in body
    assert f'hx-post="/runs/{FAILED}/delete"' in body
    assert re.search(r'class="button button--danger"\s+type="submit">Yes', body)


def test_deleting_goes_through_the_api_and_back_to_the_list(
    client: TestClient, writes: list[tuple[str, str, dict[str, object], str | None]]
) -> None:
    response = client.post(f"/runs/{FAILED}/delete", headers=HX)

    assert [(method, path) for method, path, *_ in writes] == [("DELETE", f"/runs/{FAILED}")]
    assert response.headers["HX-Redirect"] == "/runs"


def test_the_run_card_names_the_agent(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    run = next(row for row in RUNS if row["id"] == STARTED)
    unset = list(_facts(client.get(f"/runs/{STARTED}", headers=HX).text).items())
    monkeypatch.setitem(run, "spec", run["spec"] | {"harness": "claude"})
    chosen = _facts(client.get(f"/runs/{STARTED}", headers=HX).text)

    labels = [label for label, _ in unset]
    assert labels.index("Agent") == labels.index("Profile") + 1
    assert dict(unset)["Agent"] == "Goose"
    assert chosen["Agent"] == "Claude Code"


def test_an_unfinished_run_says_why_it_stays(client: TestClient) -> None:
    body = client.post(f"/runs/{STARTED}/delete", headers=HX).text

    assert "Refused: only a Run that has ended can be deleted. Stop it first." in body


def test_the_rerun_confirm_lists_what_the_new_run_gets(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}/rerun", headers=HX).text

    assert "Rerun?</h2>" in body
    assert f"Are you sure you want to rerun {STARTED}?" in body
    assert "A new run will be created with these options:" in body
    facts = _facts(body)
    assert list(facts) == ["Spec", "Image", "Profile", "Runner", "Timeouts"]
    assert facts["Runner"] == "any live runner with a free slot"


def test_a_confirm_without_htmx_comes_inside_the_shell(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}/stop").text

    assert "<!DOCTYPE html>" in body
    assert "Stop run?</h2>" in body


def test_a_panel_asked_for_as_a_page_closes_back_to_the_list(client: TestClient) -> None:
    page = client.get(f"/runs/{STARTED}").text
    fragment = client.get(f"/runs/{STARTED}", headers=HX).text

    assert 'hx-get="/overlay/close"' in fragment
    assert 'hx-get="/overlay/close"' not in page
    assert 'href="/runs"' in page


def test_a_confirm_asked_for_as_a_page_closes_back_to_the_run(client: TestClient) -> None:
    page = client.get(f"/runs/{STARTED}/stop").text
    fragment = client.get(f"/runs/{STARTED}/stop", headers=HX).text

    assert f'hx-get="/runs/{STARTED}"' in fragment
    assert f'hx-get="/runs/{STARTED}"' not in page
    assert f'href="/runs/{STARTED}"' in page


def test_stopping_goes_through_the_api_and_shows_the_run_again(
    client: TestClient, writes: list[tuple[str, str, dict[str, object], str | None]]
) -> None:
    body = client.post(f"/runs/{STARTED}/stop", headers=HX).text

    assert [(method, path) for method, path, *_ in writes] == [("POST", f"/runs/{STARTED}/stop")]
    assert ">STOPPING</span>" in body
    assert "<!DOCTYPE html>" not in body


def test_without_htmx_stop_comes_back_to_the_run(client: TestClient) -> None:
    response = client.post(f"/runs/{STARTED}/stop", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/runs/{STARTED}"


def test_rerun_posts_the_spec_under_the_rendered_key(
    client: TestClient, writes: list[tuple[str, str, dict[str, object], str | None]]
) -> None:
    body = client.get(f"/runs/{STARTED}/rerun", headers=HX).text
    key = re.findall(r'name="key" value="(\w+)"', body)[0]

    first = client.post(f"/runs/{STARTED}/rerun", data={"key": key}, headers=HX)
    client.post(f"/runs/{STARTED}/rerun", data={"key": key}, headers=HX)

    assert first.headers["HX-Redirect"] == "/runs/run_a0c311"
    assert [(path, sent) for _, path, _, sent in writes] == [("/runs", key), ("/runs", key)]
    assert writes[0][2] == RUNS[0]["spec"]


def test_the_overlay_is_a_fragment_not_a_page(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}", headers=HX).text

    assert "<!DOCTYPE html>" not in body
    assert '<header class="topbar">' not in body


def test_without_htmx_the_overlay_comes_inside_the_shell(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}").text

    assert '<header class="topbar">' in body
    assert "panel--run" in body


def test_new_run_is_not_taken_for_a_run_id(client: TestClient) -> None:
    assert "panel--dialog" in client.get("/runs/new", headers=HX).text


def test_an_unknown_run_answers_in_the_overlay(client: TestClient) -> None:
    response = client.get("/runs/run_nope", headers=HX)

    assert response.status_code == 200
    assert "<!DOCTYPE html>" not in response.text
    assert "Not found: it was deleted, or never existed." in response.text


def test_an_api_failure_names_its_error_id_and_no_path() -> None:
    answer = httpx.Response(
        500,
        json={"error": "internal", "error_id": "ab12cd"},
        request=httpx.Request("GET", "http://api.example.com/api/v1/runs/run_alpha"),
    )

    assert detail_of(answer) == " (error ab12cd)"


def test_the_overlay_never_renders_a_secret(client: TestClient) -> None:
    body = client.get(f"/runs/{STARTED}", headers=HX).text

    # The MCP card names a server's credential by its secret's name, as the board draws it.
    assert "alpha-token" not in re.sub(r'(/secrets/|>)alpha-token(?=["<])', "", body)
    assert "operator-token" not in body
    assert "Bearer" not in body
    assert "Authorization" not in body


def test_the_overlay_redraws_its_header_and_overview(client: TestClient) -> None:
    overview = client.get(f"/runs/{STARTED}", headers=HX).text
    terminal = client.get(f"/runs/{STARTED}/terminal", headers=HX).text

    assert 'id="run-header"' in overview and 'id="run-overview"' in overview
    assert re.search(
        rf'hx-get="/runs/{STARTED}"\s+hx-trigger="every 5s"\s+'
        r'hx-select-oob="#run-header,#run-overview"\s+hx-swap="none"',
        overview,
    )
    assert 'hx-select-oob="#run-header"' in terminal


def test_the_overview_names_its_policies(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(policy_row(MODELPOL), "name", "model_alpha")
    monkeypatch.setitem(policy_row(MCPPOL), "name", "alpha-search")
    body = client.get(f"/runs/{STARTED}", headers=HX).text

    assert re.search(rf'hx-get="/policies/{MODELPOL}"\s+hx-target="#overlay">model_alpha</a>', body)
    assert "edited from alpha-search" in body
    assert re.search(r"<dt>Created with</dt>\s*<dd>\s*<a[^>]*>alpha-search</a>", body)


def test_a_run_opens_once_its_policy_is_deleted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = [row for row in POLICIES if row["id"] != MODELPOL]
    monkeypatch.setattr(stub_api, "POLICIES", kept)
    response = client.get(f"/runs/{STARTED}", headers=HX)

    assert response.status_code == 200
    assert f'hx-get="/policies/{MODELPOL}"' not in response.text


def test_a_started_run_offers_suspend_and_a_suspended_one_resume(
    client: TestClient, writes: list[tuple[str, str, dict[str, object], str | None]]
) -> None:
    started = client.get(f"/runs/{STARTED}", headers=HX).text
    assert f'hx-post="/runs/{STARTED}/suspend"' in started
    assert (
        'hx-post="/runs/run_1e0c6b/suspend"' not in client.get(f"/runs/{FAILED}", headers=HX).text
    )

    suspended = client.post(f"/runs/{STARTED}/suspend", headers=HX).text

    assert ">SUSPENDED</span>" in suspended
    assert f'hx-post="/runs/{STARTED}/resume"' in suspended
    assert f'hx-get="/runs/{STARTED}/stop"' in suspended
    assert _facts(suspended)["State"] == "SUSPENDED · paused by alpha"
    terminal = client.get(f"/runs/{STARTED}/terminal", headers=HX).text
    assert "suspended: resume the run to go on" in terminal
    assert ">SUSPENDED</span>" in client.get("/runs").text

    resumed = client.post(f"/runs/{STARTED}/resume", headers=HX).text

    assert ">STARTED</span>" in resumed
    assert [path for _, path, *_ in writes] == [
        f"/runs/{STARTED}/suspend",
        f"/runs/{STARTED}/resume",
    ]


def test_without_htmx_suspend_comes_back_to_the_run(client: TestClient) -> None:
    response = client.post(f"/runs/{STARTED}/suspend", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/runs/{STARTED}"


def test_a_refused_suspend_is_worded(client: TestClient) -> None:
    body = client.post(f"/runs/{FAILED}/suspend", headers=HX).text

    assert "only a started Run can be suspended or resumed" in body
