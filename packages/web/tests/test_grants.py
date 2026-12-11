import html
import re
from collections.abc import Iterator

import pytest
from conftest import log_in
from fastapi.testclient import TestClient
from stub_api import GRANT_SETTINGS, RUNS, WRITES

RUN = "run_9f21c4"
QUIET = "run_7c08ab"
HX = {"HX-Request": "true"}
DOCS = f"grant_{3:032x}"
SERVER = f"grant_{4:032x}"
PUSH = f"grant_{1:032x}"


@pytest.fixture(autouse=True)
def fresh_writes() -> Iterator[None]:
    WRITES.clear()
    yield
    WRITES.clear()


def _text(markup: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", markup)).strip())


def _card(body: str, name: str) -> str:
    start = body.index(f'id="grants-{name}"')
    return _text(body[start : body.index("</section>", start)])


def test_a_run_with_requests_shows_the_tab_and_the_count(client: TestClient) -> None:
    body = client.get(f"/runs/{RUN}").text

    assert f'hx-get="/runs/{RUN}/grants"' in body
    assert "Grants · 2" in body
    assert "2 grant requests wait" in _text(body)
    assert f'href="/runs/{QUIET}/grants"' not in client.get(f"/runs/{QUIET}").text


def test_the_runs_list_marks_a_run_whose_requests_wait(client: TestClient) -> None:
    rows = client.get("/runs").text.split("<tr")

    [marked] = [row for row in rows if RUN in row]
    assert "2 grants" in _text(marked)
    assert all("grants" not in _text(row) for row in rows if QUIET in row)


def test_the_tab_lists_what_waits_what_holds_and_what_happened(client: TestClient) -> None:
    body = client.get(f"/runs/{RUN}/grants").text
    waiting, active, history = (_card(body, name) for name in ("waiting", "active", "history"))

    assert "2 requests wait for your answer · the Run keeps working" in _text(body)
    assert "network https://docs.alpha.example.com #3 · asked 2m ago" in waiting
    assert "THE AGENT'S WORDS" in waiting
    assert "&lt;b&gt;alpha&lt;/b&gt;" in body and "<b>alpha</b>" not in body
    assert "mcp alpha · every tool #4" in waiting
    assert "the agent never sees it" in waiting
    assert "Allow once Allow for 60 min Allow for this Run Deny" in waiting
    assert "network https://pypi.example.com #2 · alpha 47m left" in active
    assert "shell git_diff #1 · alpha for this Run Revoke" in active
    assert "denied by" not in active and "a deny there still wins" in active
    assert "refused · grant_limit" in history
    assert "as many grants waiting or in force as it may" in history
    assert "mcp beta · every tool #8 expired" in history
    assert "network https://api.example.com #7 used once" in history


@pytest.mark.parametrize(
    ("mode", "term"),
    [("once", "once · not used yet"), ("timed", "1h left"), ("run", "for this Run")],
)
def test_allowing_sends_the_mode_and_moves_the_request(
    client: TestClient, mode: str, term: str
) -> None:
    body = client.post(f"/runs/{RUN}/grants/{DOCS}/allow", data={"mode": mode}, headers=HX).text

    assert [("POST", f"/runs/{RUN}/grants/{DOCS}/allow", {"mode": mode}, None)] == WRITES
    assert "docs.alpha.example.com" not in _card(body, "waiting")
    assert f"network https://docs.alpha.example.com #3 · admin {term}" in _card(body, "active")
    assert "Grants · 1" in body


def test_an_allow_without_a_mode_is_not_sent(client: TestClient) -> None:
    body = client.post(f"/runs/{RUN}/grants/{DOCS}/allow", data={}, headers=HX).text

    assert WRITES == []
    assert "Pick how long." in body


def test_deny_and_revoke_land_in_the_history(client: TestClient) -> None:
    client.post(f"/runs/{RUN}/grants/{SERVER}/deny", headers=HX)
    body = client.post(f"/runs/{RUN}/grants/{PUSH}/revoke", headers=HX).text

    history = _card(body, "history")
    assert "mcp alpha · every tool #4 denied by admin" in history
    assert "shell git_diff #1 revoked by admin" in history
    assert [write[1] for write in WRITES] == [
        f"/runs/{RUN}/grants/{SERVER}/deny",
        f"/runs/{RUN}/grants/{PUSH}/revoke",
    ]


def test_an_answer_already_given_redraws_the_tab_with_the_reason(client: TestClient) -> None:
    client.post(f"/runs/{RUN}/grants/{DOCS}/deny", headers=HX)
    body = client.post(f"/runs/{RUN}/grants/{DOCS}/allow", data={"mode": "run"}, headers=HX).text

    assert "Refused: the request was already answered. Reload the page." in body
    assert 'id="run-grants"' in body


def test_a_user_who_cannot_operate_reads_but_cannot_answer(anonymous: TestClient) -> None:
    log_in(anonymous, "beta")

    body = anonymous.get(f"/runs/{RUN}/grants").text

    assert "docs.alpha.example.com" in _card(body, "waiting")
    assert "grants__answer" not in body and "Revoke<" not in body


def test_a_run_that_is_not_started_offers_no_answer(client: TestClient) -> None:
    next(row for row in RUNS if row["id"] == RUN)["status"] = "STOPPING"

    body = client.get(f"/runs/{RUN}/grants").text

    assert "docs.alpha.example.com" in _card(body, "waiting")
    assert "grants__answer" not in body


def test_a_run_without_grants_falls_back_to_the_overview(client: TestClient) -> None:
    body = client.get(f"/runs/{QUIET}/grants").text

    assert 'id="run-overview"' in body and 'id="run-grants"' not in body


def test_the_policies_page_sets_the_grant_window(client: TestClient) -> None:
    page = client.get("/policies").text
    assert "Grant window" in page and 'value="60"' in page and "the default" in page

    answer = client.post("/grant-settings", data={"window_minutes": "90"}, follow_redirects=False)

    assert answer.status_code == 303 and answer.headers["location"] == "/policies"
    assert WRITES == [("PUT", "/grant-settings", {"window_minutes": 90}, None)]
    assert GRANT_SETTINGS["window_minutes"] == 90
    assert "Allow for 90 min" in client.get(f"/runs/{RUN}/grants").text
    assert "changed by admin" in client.get("/policies").text


@pytest.mark.parametrize("typed", ["0", "1441", "an hour"])
def test_a_window_out_of_range_is_not_sent(client: TestClient, typed: str) -> None:
    body = client.post("/grant-settings", data={"window_minutes": typed}, headers=HX).text

    assert WRITES == []
    assert "A window is 1 to 1440 minutes." in body
    assert f'value="{typed}"' in body


def test_a_filtered_policies_table_leaves_the_window_alone(client: TestClient) -> None:
    body = client.get("/policies?kind=mcp", headers=HX).text

    assert "Grant window" not in body


def test_only_policy_writers_change_the_window(anonymous: TestClient) -> None:
    log_in(anonymous, "beta")

    body = anonymous.get("/policies").text

    assert "Grant window" in body and 'name="window_minutes"' not in body
