import re
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stub_api import WRITES

ALPHA = "rnr_8c1f42aa"
DELTA = "rnr_91ba35dd"
HX = {"HX-Request": "true"}


@pytest.fixture
def writes() -> Iterator[list[Any]]:
    WRITES.clear()
    yield WRITES
    WRITES.clear()


def _facts(body: str, card: str) -> dict[str, str]:
    section = body.split(f">{card}</h3>", 1)[1].split("</section>", 1)[0]
    pairs = re.findall(r"<dt>([^<]+)</dt>\s*<dd[^>]*>([^<]+)</dd>", section)
    return {label: value.strip() for label, value in pairs}


def test_the_overview_shows_what_naos_cli_dials_and_pins(client: TestClient) -> None:
    body = client.get(f"/runners/{ALPHA}", headers=HX).text

    assert _facts(body, "DIRECT CONSOLE") == {
        "State": "on \u00b7 listening",
        "Address": "alpha-01.example.com:7443",
        "Fingerprint": "sha256 9f9f9f\u20269f9f9f",
    }
    assert f'hx-get="/runners/{ALPHA}/direct-console"' in body


def test_a_runner_never_turned_on_is_off(client: TestClient) -> None:
    body = client.get(f"/runners/{DELTA}", headers=HX).text

    assert _facts(body, "DIRECT CONSOLE")["State"] == "off"


def test_the_form_holds_the_setting_and_saving_reaches_the_api(
    client: TestClient, writes: list[object]
) -> None:
    form = client.get(f"/runners/{DELTA}/direct-console", headers=HX).text
    assert 'name="enabled"' in form and "checked" not in form.split('name="enabled"')[1][:80]

    saved = client.post(
        f"/runners/{DELTA}/direct-console",
        data={"enabled": "on", "address": "192.0.2.7", "port": "7443"},
        headers=HX,
    )

    assert saved.headers["HX-Redirect"] == f"/runners/{DELTA}"
    assert writes == [
        (
            "PUT",
            f"/runners/{DELTA}/direct-console",
            {"enabled": True, "address": "192.0.2.7", "port": 7443},
            None,
        )
    ]
    body = client.get(f"/runners/{DELTA}", headers=HX).text
    assert _facts(body, "DIRECT CONSOLE")["State"] == "on \u00b7 waiting for the runner"


def test_a_port_the_api_refuses_stays_in_the_form(client: TestClient) -> None:
    refused = client.post(
        f"/runners/{DELTA}/direct-console",
        data={"enabled": "on", "address": "192.0.2.7", "port": "80"},
        headers=HX,
    )

    assert refused.status_code == 200
    assert 'class="dialog__error"' in refused.text
    assert 'value="192.0.2.7"' in refused.text


def test_a_port_that_is_no_number_never_reaches_the_api(
    client: TestClient, writes: list[object]
) -> None:
    refused = client.post(
        f"/runners/{DELTA}/direct-console",
        data={"address": "192.0.2.7", "port": "7443; rm"},
        headers=HX,
    )

    assert "The port is a number" in refused.text
    assert writes == []


def test_without_htmx_the_form_is_a_page_and_saving_redirects(client: TestClient) -> None:
    page = client.get(f"/runners/{ALPHA}/direct-console")
    saved = client.post(
        f"/runners/{ALPHA}/direct-console",
        data={"address": "alpha-01.example.com", "port": "7443"},
        follow_redirects=False,
    )

    assert "Direct console of alpha" in page.text and "<html" in page.text
    assert (saved.status_code, saved.headers["location"]) == (303, f"/runners/{ALPHA}")
