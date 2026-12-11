import copy
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from naos_web.app import create_app
from naos_web.client import ApiClient
from naos_web.clock import get_now
from naos_web.sessions import COOKIE, Credential
from naos_web.settings import get_settings

sys.path.insert(0, str(Path(__file__).parent))

from stub_api import (  # noqa: E402
    ACCOUNT_WRITES,
    CHECKPOINTS,
    CHOSEN,
    DIRECT,
    GRANT_SETTINGS,
    GRANTS,
    GROUPS,
    LOGGED_OUT,
    MERGES,
    NOW,
    PEOPLE,
    RUNNERS,
    RUNS,
    USERS,
    stub,
)


@pytest.fixture(autouse=True)
def test_host(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("NAOS_WEB_ALLOWED_HOSTS", '["testserver"]')
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# The stub's writes edit its rows in place; each test starts from the rows the board draws.
@pytest.fixture(autouse=True)
def fresh_runs() -> Iterator[None]:
    saved, runners, merges = copy.deepcopy(RUNS), copy.deepcopy(RUNNERS), copy.deepcopy(MERGES)
    people, users, groups = copy.deepcopy(PEOPLE), copy.deepcopy(USERS), copy.deepcopy(GROUPS)
    direct = copy.deepcopy(DIRECT)
    grants, window = copy.deepcopy(GRANTS), copy.deepcopy(GRANT_SETTINGS)
    yield
    GRANTS.clear()
    GRANTS.update(grants)
    GRANT_SETTINGS.update(window)
    PEOPLE.clear()
    PEOPLE.update(people)
    USERS[:] = users
    GROUPS[:] = groups
    LOGGED_OUT.clear()
    ACCOUNT_WRITES.clear()
    RUNS[:] = saved
    RUNNERS[:] = runners
    MERGES.clear()
    MERGES.update(merges)
    CHECKPOINTS.clear()
    DIRECT.clear()
    DIRECT.update(direct)


def stubbed() -> FastAPI:
    app = create_app()
    app.state.api = ApiClient(
        "http://api.example.com", timeout=5.0, transport=httpx.ASGITransport(app=stub)
    )
    # The stub's rows are placed around one instant; the page reads the same one.
    app.dependency_overrides[get_now] = lambda: NOW
    return app


def log_in(client: TestClient, name: str = "admin") -> None:
    answer = client.post("/login", data={"name": name, "password": CHOSEN}, follow_redirects=False)
    assert answer.status_code == 303, answer.text


@pytest.fixture
def client() -> TestClient:
    signed_in = TestClient(stubbed())
    log_in(signed_in)
    return signed_in


@pytest.fixture
def anonymous() -> TestClient:
    return TestClient(stubbed())


# No api answers, so the session is put in place by hand rather than logged in for.
@pytest.fixture
def offline() -> TestClient:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to the api", request=request)

    app = create_app()
    app.state.api = ApiClient(
        "http://api.example.com", timeout=5.0, transport=httpx.MockTransport(refuse)
    )
    me = {"id": "usr_4e1f09" + "0" * 26, "name": "admin", "features": [], "must_change": False}
    session = app.state.sessions.start(
        me, Credential("k1.admin.0.4102444800." + "a" * 32, "b" * 64, 4102444800), int(time.time())
    )
    offline_client = TestClient(app)
    offline_client.cookies.set(COOKIE, session.id)
    return offline_client
