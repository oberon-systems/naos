import httpx
import pytest
from conftest import log_in
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from stub_api import CHOSEN, LOGGED_OUT, PEOPLE, _issued

from naos_web.app import create_app
from naos_web.client import ApiClient
from naos_web.sessions import COOKIE


def test_a_page_without_a_session_asks_to_log_in(anonymous: TestClient) -> None:
    answer = anonymous.get("/runs?state=failed", follow_redirects=False)

    assert answer.status_code == 303
    assert answer.headers["location"] == "/login?next=/runs%3Fstate%3Dfailed"


def test_an_htmx_request_without_a_session_reloads_into_the_login(anonymous: TestClient) -> None:
    headers = {"HX-Request": "true", "HX-Current-URL": "http://testserver/secrets"}
    answer = anonymous.get("/runs", headers=headers, follow_redirects=False)

    assert answer.status_code == 200
    assert answer.headers["hx-redirect"] == "/login?next=/secrets"


def test_the_login_page_and_the_static_files_need_no_session(anonymous: TestClient) -> None:
    page = anonymous.get("/login?next=/secrets")

    assert page.status_code == 200
    assert 'name="next" value="/secrets"' in page.text
    assert "the first start creates admin with the password admin" in page.text
    assert anonymous.get("/healthz").status_code == 200


def test_a_login_keeps_the_session_in_a_strict_http_only_cookie(anonymous: TestClient) -> None:
    form = {"name": "Admin", "password": CHOSEN, "next": "/secrets"}
    answer = anonymous.post("/login", data=form, follow_redirects=False)

    assert answer.status_code == 303
    assert answer.headers["location"] == "/secrets"
    cookie = answer.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=")
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert "Secure" not in cookie
    assert anonymous.get("/runs", follow_redirects=False).status_code == 200


@pytest.mark.parametrize("target", ["//example.com/x", "https://example.com", "/\\example.com"])
def test_a_login_never_sends_the_browser_off_the_ui(anonymous: TestClient, target: str) -> None:
    form = {"name": "admin", "password": CHOSEN, "next": target}
    answer = anonymous.post("/login", data=form, follow_redirects=False)

    assert answer.headers["location"] == "/runs"


def test_a_wrong_password_is_said_and_sets_no_cookie(anonymous: TestClient) -> None:
    form = {"name": "admin", "password": "wrong", "next": "/runs"}
    answer = anonymous.post("/login", data=form, follow_redirects=False)

    assert answer.status_code == 401
    assert "The name or the password is wrong" in answer.text
    assert 'value="admin"' in answer.text
    assert "set-cookie" not in answer.headers


def test_a_temporary_password_opens_nothing_but_the_change(anonymous: TestClient) -> None:
    form = {"name": "gamma", "password": CHOSEN, "next": "/secrets"}
    first = anonymous.post("/login", data=form, follow_redirects=False)

    assert first.headers["location"] == "/password?next=/secrets"
    assert anonymous.get("/runs", follow_redirects=False).headers["location"] == "/password"
    page = anonymous.get("/password?next=/secrets")
    assert "Choose your own password" in page.text
    assert "gamma signed in with a temporary password" in page.text
    assert 'form="logout"' in page.text


def test_the_new_password_must_be_typed_twice_the_same(anonymous: TestClient) -> None:
    log_in(anonymous, "gamma")
    form = {"current": CHOSEN, "new": "beta-chosen-0002", "repeat": "beta-chosen-0003"}
    answer = anonymous.post("/password", data=form, follow_redirects=False)

    assert answer.status_code == 422
    assert "The two new passwords differ." in answer.text


def test_a_refused_change_says_why(anonymous: TestClient) -> None:
    log_in(anonymous, "gamma")
    form = {"current": "wrong", "new": "beta-chosen-0002", "repeat": "beta-chosen-0002"}
    answer = anonymous.post("/password", data=form, follow_redirects=False)

    assert answer.status_code == 422
    assert "The current password is wrong." in answer.text


def test_a_changed_password_opens_the_ui(anonymous: TestClient) -> None:
    log_in(anonymous, "gamma")
    form = {
        "current": CHOSEN,
        "new": "beta-chosen-0002",
        "repeat": "beta-chosen-0002",
        "next": "/secrets",
    }
    answer = anonymous.post("/password", data=form, follow_redirects=False)

    assert answer.status_code == 303
    assert answer.headers["location"] == "/secrets"
    assert PEOPLE["gamma"]["must_change"] is False
    assert anonymous.get("/runs", follow_redirects=False).status_code == 200


def test_a_logout_ends_the_session_here_and_at_the_api(client: TestClient) -> None:
    answer = client.post("/logout", follow_redirects=False)

    assert answer.status_code == 303
    assert answer.headers["location"] == "/login"
    assert LOGGED_OUT == ["admin"]
    assert client.get("/runs", follow_redirects=False).status_code == 303


def test_a_session_the_api_stops_taking_asks_to_log_in_again() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json=_issued("admin"))
        if request.url.path == "/api/v1/auth/me":
            return httpx.Response(200, json={"id": "usr_4e1f09", "name": "admin"} | PEOPLE["admin"])
        return httpx.Response(401, json={"detail": "operator request is not signed"})

    app = create_app()
    app.state.api = ApiClient(
        "http://api.example.com", timeout=5.0, transport=httpx.MockTransport(answer)
    )
    browser = TestClient(app)
    log_in(browser)
    first = browser.get("/secrets", follow_redirects=False)
    second = browser.get("/runs", follow_redirects=False)

    assert first.status_code == 303
    assert first.headers["location"] == "/login?next=/secrets"
    assert second.headers["location"] == "/login?next=/runs"


def test_the_top_bar_names_the_user_and_offers_the_way_out(client: TestClient) -> None:
    page = client.get("/runs").text

    assert '<summary class="chip usermenu__chip">admin \u25be</summary>' in page
    assert "usr_4e1f09" in page
    assert 'href="/password"' in page
    assert 'action="/logout"' in page


def test_a_button_is_shown_only_with_the_feature_it_needs(
    client: TestClient, anonymous: TestClient
) -> None:
    log_in(anonymous, "beta")
    granted, denied = client.get("/secrets").text, anonymous.get("/secrets").text

    assert 'href="/runs/new"' not in anonymous.get("/runs").text
    for page in (granted, denied):
        assert "alpha-token" in page
    assert 'href="/secrets/_new"' in granted
    assert 'href="/secrets/_new"' not in denied
    assert "/rotate" in granted
    assert "/rotate" not in denied


def test_a_terminal_without_a_session_is_closed(anonymous: TestClient) -> None:
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        anonymous.websocket_connect("/runs/run_0d4492/terminal/ws"),
    ):
        pass

    assert closed.value.code == 1008
