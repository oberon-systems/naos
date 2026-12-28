import http.server
import io
import json
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlmodel import Session, select
from starlette.websockets import WebSocketDisconnect

from naos_api import attempts, cli, credentials, users
from naos_api.app import build_v1_router, create_app
from naos_api.cli import main
from naos_api.features import EVERY
from naos_api.models import AuditEvent, AuditEventUser, User, UserPassword
from naos_api.settings import Settings, get_settings

MASTER = {"k1": "a" * 64}
CHOSEN = "alpha-chosen-0001"
CHOSEN_FILE_TEXT = CHOSEN + "\n"

Configure = Callable[..., Settings]
Login = Callable[[], credentials.Issued]


@pytest.fixture
def api(settings: Settings, configure: Configure) -> TestClient:
    configure(master_keys=MASTER, master_kid="k1")
    return TestClient(create_app())


def signed(
    issued: credentials.Issued, method: str, target: str, body: bytes = b"", at: int | None = None
) -> dict[str, str]:
    now = int(time.time()) if at is None else at
    return credentials.headers(issued, method, target, body, now)


def issued_of(answer: Response) -> credentials.Issued:
    body = answer.json()
    return credentials.Issued(body["credential"], body["key"], body["expires_at"])


def log_in(api: TestClient, name: str, password: str) -> credentials.Issued:
    answer = api.post("/api/v1/auth/login", json={"name": name, "password": password})
    assert answer.status_code == 200, answer.text
    return issued_of(answer)


def change(api: TestClient, issued: credentials.Issued, current: str, new: str) -> Response:
    body = json.dumps({"current": current, "new": new}).encode()
    path = "/api/v1/auth/password"
    headers = signed(issued, "POST", path, body) | {"Content-Type": "application/json"}
    answer: Response = api.post(path, content=body, headers=headers)
    return answer


@pytest.fixture
def login(api: TestClient) -> Login:
    """Logs in as admin, whose first password was changed to CHOSEN."""
    first = log_in(api, "admin", "admin")
    assert change(api, first, "admin", CHOSEN).status_code == 200

    def issue() -> credentials.Issued:
        return log_in(api, "admin", CHOSEN)

    return issue


def engine_of(api: TestClient) -> Any:
    return cast(FastAPI, api.app).state.db.engine


def add_user(api: TestClient, name: str, password: str = CHOSEN) -> str:
    user_id = users.new_user_id()
    with Session(engine_of(api)) as session:
        session.add(User(id=user_id, name=name, created_at=int(time.time())))
        hashed = users._hasher.hash(password)
        session.add(UserPassword(user_id=user_id, hash=hashed, must_change=False, changed_at=0))
        session.commit()
    return user_id


def runs(api: TestClient, issued: credentials.Issued) -> int:
    code: int = api.get("/api/v1/runs", headers=signed(issued, "GET", "/api/v1/runs")).status_code
    return code


def test_v1_routes_are_denied_before_handler_runs(settings: Settings) -> None:
    calls: list[str] = []
    probe = APIRouter()

    @probe.get("/probe")
    def handler() -> dict[str, str]:
        calls.append("reached")
        return {"status": "reached"}

    app = create_app()
    app.include_router(build_v1_router(probe))
    response = TestClient(app).get("/api/v1/probe")

    assert response.status_code == 401
    assert calls == []


def test_admin_logs_in_with_admin_and_must_change_the_password_first(api: TestClient) -> None:
    first = log_in(api, "Admin", "admin")
    me = api.get("/api/v1/auth/me", headers=signed(first, "GET", "/api/v1/auth/me"))
    refused = api.get("/api/v1/runs", headers=signed(first, "GET", "/api/v1/runs"))

    changed = change(api, first, "admin", CHOSEN)
    second = issued_of(changed)

    assert me.json()["name"] == "admin"
    assert me.json()["must_change"] is True
    assert set(me.json()["features"]) == {str(feature) for feature in EVERY}
    assert refused.status_code == 403
    assert refused.json()["error"] == "password_change_required"
    assert changed.status_code == 200
    assert changed.json()["must_change"] is False
    assert runs(api, first) == 401
    assert runs(api, second) == 200
    assert log_in(api, "admin", CHOSEN).expires_at > 0


def test_credentials_are_off_without_a_master_key(settings: Settings) -> None:
    answer = TestClient(create_app()).post(
        "/api/v1/auth/login", json={"name": "admin", "password": "admin"}
    )

    assert answer.status_code == 503


def test_a_second_app_creates_no_second_admin(api: TestClient, login: Login) -> None:
    TestClient(create_app())
    with Session(engine_of(api)) as session:
        names = session.exec(select(User.name)).all()

    assert names == ["admin"]
    assert runs(api, login()) == 200


@pytest.mark.parametrize(
    ("current", "new", "code"),
    [
        ("wrong-password-0001", "beta-password-0001", "password_wrong"),
        ("admin", "short", "password_too_short"),
        ("admin", "admin", "password_too_short"),
    ],
)
def test_a_password_change_is_refused_with_a_code(
    api: TestClient, current: str, new: str, code: str
) -> None:
    answer = change(api, log_in(api, "admin", "admin"), current, new)

    assert answer.status_code == 422
    assert answer.json()["error"] == code
    assert set(answer.json()) == {"error", "error_id"}


def test_the_same_password_is_no_change(api: TestClient, login: Login) -> None:
    answer = change(api, login(), CHOSEN, CHOSEN)

    assert answer.json()["error"] == "password_unchanged"


def test_a_wrong_password_is_refused_and_audited_for_the_user(api: TestClient) -> None:
    wrong = api.post("/api/v1/auth/login", json={"name": "admin", "password": "beta"})
    unknown = api.post("/api/v1/auth/login", json={"name": "gamma", "password": "beta"})
    with Session(engine_of(api)) as session:
        refused = session.exec(
            select(AuditEvent).where(AuditEvent.event == "user_login_refused")
        ).all()
        who = session.get(AuditEventUser, refused[0].id)

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"] == unknown.json()["error"] == "login_refused"
    assert [event.data for event in refused] == [{"reason": "password"}]
    assert who is not None and who.user_name == "admin"


def test_a_name_is_locked_after_too_many_failed_logins(api: TestClient) -> None:
    for _ in range(attempts.LIMIT):
        api.post("/api/v1/auth/login", json={"name": "admin", "password": "beta"})

    locked = api.post("/api/v1/auth/login", json={"name": "admin", "password": "admin"})
    other = api.post("/api/v1/auth/login", json={"name": "gamma", "password": "beta"})

    assert locked.status_code == 429
    assert locked.json()["error"] == "login_locked"
    assert other.status_code == 401


def _reset(tmp_path: Path, password: str, *user: str) -> int:
    path = tmp_path / "password"
    path.write_text(f"{password}\n")
    return main(["reset-password", *user, "--password-file", str(path)])


def test_the_command_resets_a_password_ends_the_sessions_and_lifts_the_lock(
    api: TestClient, login: Login, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = cast(FastAPI, api.app)
    monkeypatch.setattr(cli, "Attempts", lambda _: app.state.attempts)
    issued = login()
    for _ in range(attempts.LIMIT):
        app.state.attempts.failed("admin")

    status = _reset(tmp_path, "alpha-reset-00001")

    old = api.get("/api/v1/auth/me", headers=signed(issued, "GET", "/api/v1/auth/me"))
    answer = api.post("/api/v1/auth/login", json={"name": "admin", "password": "alpha-reset-00001"})
    with Session(app.state.db.engine) as session:
        events = session.exec(
            select(AuditEvent).where(AuditEvent.event == "user_password_reset")
        ).all()
    assert status == 0
    assert old.status_code == 401
    assert answer.status_code == 200
    assert answer.json()["must_change"] is True
    assert [event.actor for event in events] == ["system"]


@pytest.mark.parametrize(
    ("password", "user", "error"),
    [("short", "admin", "at least 12 characters"), (CHOSEN, "beta", "no user is named beta")],
)
def test_the_command_refuses_a_short_password_and_an_unknown_user(
    api: TestClient,
    login: Login,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    password: str,
    user: str,
    error: str,
) -> None:
    assert _reset(tmp_path, password, user) == 1
    assert error in capsys.readouterr().err
    login()


def test_the_command_asks_twice_and_only_on_a_terminal(
    api: TestClient,
    login: Login,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers = iter(["alpha-reset-00001", "alpha-reset-00002", *["alpha-reset-00001"] * 2])
    monkeypatch.setattr("getpass.getpass", lambda _: next(answers))
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert main(["reset-password"]) == 1
    assert "pass --password-file" in capsys.readouterr().err

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert main(["reset-password"]) == 1
    assert "the passwords differ" in capsys.readouterr().err
    login()

    assert main(["reset-password", "Admin"]) == 0
    log_in(api, "admin", "alpha-reset-00001")


def test_the_command_says_when_the_lock_stays_and_the_user_is_disabled(
    api: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    user_id = add_user(api, "beta")
    with Session(cast(FastAPI, api.app).state.db.engine) as session:
        user = session.get_one(User, user_id)
        user.disabled_at = 1
        session.add(user)
        session.commit()
    monkeypatch.setattr(cli, "Attempts", lambda _: attempts.Attempts("redis://127.0.0.1:1/0"))

    assert _reset(tmp_path, "beta-reset-000001", "beta") == 0
    said = capsys.readouterr()
    assert "stays until it ends" in said.err
    assert "beta is disabled" in said.out


@pytest.mark.parametrize("command", ["reset-password", "migrate", "register-image"])
def test_a_command_without_settings_names_what_is_missing_and_asks_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    monkeypatch.delenv("NAOS_DATABASE_URL", raising=False)
    monkeypatch.setenv("NAOS_MASTER_KEYS", '{"k1": "placeholder-key"}')
    get_settings.cache_clear()

    assert main([command]) == 1

    said = capsys.readouterr().err
    assert "NAOS_DATABASE_URL not set; NAOS_MASTER_KEYS not valid" in said
    assert f"docker compose exec api naos-api {command}" in said
    assert "placeholder-key" not in said

    monkeypatch.setenv("NAOS_MASTER_KEYS", "placeholder-key")
    assert main([command]) == 1
    said = capsys.readouterr().err
    assert "master_keys" in said
    assert "placeholder-key" not in said


def test_a_command_says_when_the_database_does_not_answer(
    settings: Settings, configure: Configure, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(database_url=f"sqlite:///{tmp_path}/none/naos.db")

    assert _reset(tmp_path, CHOSEN) == 1
    assert "the database refused: unable to open" in capsys.readouterr().err


def test_a_disabled_user_cannot_log_in_and_its_credentials_end(api: TestClient) -> None:
    user_id = add_user(api, "beta")
    issued = log_in(api, "beta", CHOSEN)
    me = api.get("/api/v1/auth/me", headers=signed(issued, "GET", "/api/v1/auth/me"))
    with Session(engine_of(api)) as session:
        user = session.get(User, user_id)
        assert user is not None
        user.disabled_at = int(time.time())
        session.add(user)
        session.commit()

    again = api.post("/api/v1/auth/login", json={"name": "beta", "password": CHOSEN})

    assert me.json()["features"] == []
    assert runs(api, issued) == 401
    assert again.status_code == 401


def test_a_logout_ends_only_the_users_own_credentials(api: TestClient, login: Login) -> None:
    add_user(api, "beta")
    admin, beta = login(), log_in(api, "beta", CHOSEN)
    path = "/api/v1/auth/logout"

    assert api.post(path, headers=signed(beta, "POST", path)).status_code == 204
    assert runs(api, beta) == 401
    assert runs(api, admin) == 200


def test_every_login_is_audited_with_the_user(api: TestClient, login: Login) -> None:
    login()
    with Session(engine_of(api)) as session:
        events = session.exec(select(AuditEvent).where(AuditEvent.event == "user_logged_in")).all()
        names = [session.get(AuditEventUser, event.id) for event in events]

    assert [who.user_name if who else None for who in names] == ["admin", "admin"]


def test_an_operator_event_names_the_user_behind_it(api: TestClient, login: Login) -> None:
    issued = login()
    path = "/api/v1/auth/logout"
    assert api.post(path, headers=signed(issued, "POST", path)).status_code == 204
    with Session(engine_of(api)) as session:
        event = session.exec(
            select(AuditEvent).where(AuditEvent.event == "operator_logged_out")
        ).one()
        who = session.get(AuditEventUser, event.id)

    assert who is not None and who.user_name == "admin"


def test_the_audit_reads_name_the_user_an_event_was_made_under(
    api: TestClient, login: Login
) -> None:
    issued = login()
    path = "/api/v1/audit?event=user_created&event=user_logged_in"
    rows = api.get(path, headers=signed(issued, "GET", path)).json()
    one = f"/api/v1/audit/{rows[-1]['id']}"
    read = api.get(one, headers=signed(issued, "GET", one)).json()

    assert [(row["event"], row["user"]) for row in rows] == [
        ("user_created", None),
        ("user_logged_in", "admin"),
        ("user_logged_in", "admin"),
    ]
    assert rows[-1]["user_id"].startswith("usr_")
    assert read["user"] == "admin"


def test_the_bearer_login_is_gone(api: TestClient) -> None:
    bearer = {"Authorization": "Bearer operator-alpha-" + "0" * 32}

    assert api.post("/api/v1/auth/credential", headers=bearer).status_code == 401
    assert api.get("/api/v1/runs", headers=bearer).status_code == 401


def test_a_signed_request_is_never_taken_twice(api: TestClient, login: Login) -> None:
    headers = signed(login(), "GET", "/api/v1/runs")

    assert api.get("/api/v1/runs", headers=headers).status_code == 200
    assert api.get("/api/v1/runs", headers=headers).status_code == 401


def test_a_signature_covers_the_method_path_query_and_body(api: TestClient, login: Login) -> None:
    issued = login()
    body = json.dumps({"name": "alpha-token", "value": "v"}).encode()
    for_query = signed(issued, "GET", "/api/v1/runs?state=failed")
    for_body = signed(issued, "POST", "/api/v1/secrets", body)
    content = {"Content-Type": "application/json"}

    assert api.get("/api/v1/runs?state=active", headers=for_query).status_code == 401
    assert (
        api.get("/api/v1/profiles", headers=signed(issued, "GET", "/api/v1/runs")).status_code
        == 401
    )
    tampered = body.replace(b'"v"', b'"w"')
    assert (
        api.post("/api/v1/secrets", content=tampered, headers=for_body | content).status_code == 401
    )
    assert api.delete(
        "/api/v1/runs", headers=signed(issued, "GET", "/api/v1/runs")
    ).status_code in (
        401,
        405,
    )


def test_a_signature_outside_the_window_is_refused(api: TestClient, login: Login) -> None:
    stale = signed(login(), "GET", "/api/v1/runs", at=int(time.time()) - 301)

    assert api.get("/api/v1/runs", headers=stale).status_code == 401


def test_an_expired_credential_is_refused(api: TestClient, login: Login) -> None:
    user_id = credentials.user_of(login().credential)
    gone = f"k1.{user_id}.0.{int(time.time()) - 1}.{int(time.time()) - 10}.{'b' * 32}"
    key = credentials.key_of(MASTER, gone)
    assert key is not None
    issued = credentials.Issued(credential=gone, key=key, expires_at=int(time.time()) - 1)

    assert api.get("/api/v1/runs", headers=signed(issued, "GET", "/api/v1/runs")).status_code == 401


def test_a_logout_ends_every_credential_and_a_signed_request_renews_one(
    api: TestClient, login: Login
) -> None:
    first = login()
    renewed = api.post(
        "/api/v1/auth/credential", headers=signed(first, "POST", "/api/v1/auth/credential")
    )
    assert renewed.status_code == 200
    second = issued_of(renewed)

    logout = api.post("/api/v1/auth/logout", headers=signed(second, "POST", "/api/v1/auth/logout"))

    assert logout.status_code == 204
    for ended in (first, second):
        assert (
            api.get("/api/v1/runs", headers=signed(ended, "GET", "/api/v1/runs")).status_code == 401
        )
    assert (
        api.get("/api/v1/runs", headers=signed(login(), "GET", "/api/v1/runs")).status_code == 200
    )


@pytest.mark.parametrize(
    "field",
    [
        {"X-Signature": "\u00e9".encode() * 32},
        {"X-Timestamp": "9" * 5000},
        {"X-Nonce": "zz"},
        {"X-Credential": "k1.0.1.x"},
    ],
)
def test_a_malformed_header_is_refused_without_a_server_error(
    api: TestClient, login: Login, field: dict[str, str | bytes]
) -> None:
    headers: dict[str, str | bytes] = {**signed(login(), "GET", "/api/v1/runs"), **field}

    assert api.get("/api/v1/runs", headers=headers).status_code == 401


def test_a_socket_upgrade_is_signed_as_a_get(api: TestClient, login: Login) -> None:
    path = "/api/v1/runs/run_alpha/attach"
    for headers in ({"Authorization": "Bearer operator-alpha-" + "0" * 32}, {}):
        with (
            pytest.raises(WebSocketDisconnect) as refused,
            api.websocket_connect(path, headers=headers),
        ):
            pass
        assert refused.value.code == 1008

    with (
        pytest.raises(WebSocketDisconnect) as missing,
        api.websocket_connect(path, headers=signed(login(), "GET", path)),
    ):
        pass
    assert missing.value.code != 1008 or "authorized" not in missing.value.reason


def test_an_encoded_path_is_signed_as_it_travels(api: TestClient, login: Login) -> None:
    path = "/api/v1/secrets/a%20b?q=%C3%A9"

    answer = api.get(path, headers=signed(login(), "GET", path))

    assert answer.status_code == 404, answer.text


def test_a_renewed_credential_never_outlives_its_session(api: TestClient, login: Login) -> None:
    now = int(time.time())
    user_id = credentials.user_of(login().credential) or ""
    with Session(engine_of(api)) as session:
        near = credentials.issue(
            session, MASTER, "k1", user_id, now, now - credentials.SESSION_SECONDS + 100
        )
    # Past its session but not expired: only a key holder could make one, as this test does.
    stale = f"k1.{user_id}.1.{now + 100}.{now - credentials.SESSION_SECONDS}.{'c' * 32}"
    over = credentials.Issued(stale, credentials.key_of(MASTER, stale) or "", now + 100)
    path = "/api/v1/auth/credential"

    renewed = api.post(path, headers=signed(near, "POST", path))
    refused = api.post(path, headers=signed(over, "POST", path))
    fresh = login()

    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["expires_at"] == near.expires_at == now + 100
    assert (
        credentials.logged_in_at(renewed.json()["credential"])
        == now - credentials.SESSION_SECONDS + 100
    )
    assert refused.status_code == 401
    assert fresh.expires_at >= now + credentials.CREDENTIAL_SECONDS


def test_a_fresh_app_is_unauthorized_without_a_handler(settings: Settings) -> None:
    app = FastAPI()
    app.include_router(build_v1_router(APIRouter()))

    assert TestClient(app).get("/api/v1/runs").status_code == 404


def test_naos_api_sign_prints_headers_the_api_takes(
    api: TestClient,
    login: Login,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    password_file = tmp_path / "password"
    password_file.write_text(CHOSEN_FILE_TEXT)

    def through_the_test_client(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        path = urllib.parse.urlsplit(request.full_url).path
        answer = api.post(path, content=request.data, headers=dict(request.header_items()))
        return io.BytesIO(answer.content)

    monkeypatch.setattr(cli, "_open", through_the_test_client)
    status = main(
        [
            "sign",
            "GET",
            "/api/v1/runs",
            "--api",
            "http://127.0.0.1:8080/",
            "--password-file",
            str(password_file),
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    headers = dict(line.split(": ", 1) for line in lines)

    assert status == 0
    assert set(headers) == {"X-Credential", "X-Timestamp", "X-Nonce", "X-Signature"}
    assert api.get("/api/v1/runs", headers=headers).status_code == 200


@pytest.mark.parametrize(
    "api_url",
    [
        "file:///etc/hostname",
        "ftp://127.0.0.1/",
        "http://192.0.2.10:8080",
        "http://localhost.example.com",
        "http://127.0.0.1:x",
        "https://alpha@example.com",
        "https://example.com/?next=x",
        "https://",
    ],
)
def test_naos_api_sign_sends_the_password_to_no_other_api(
    api_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    password_file = tmp_path / "password"
    password_file.write_text(CHOSEN)

    def never(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        raise AssertionError(request.full_url)

    monkeypatch.setattr(cli, "_open", never)

    status = main(
        ["sign", "GET", "/api/v1/runs", "--api", api_url, "--password-file", str(password_file)]
    )

    assert status == 1


@pytest.mark.parametrize(
    ("api_url", "base"),
    [
        ("https://api.example.com/", "https://api.example.com"),
        ("http://localhost:8080", "http://localhost:8080"),
        ("http://[::1]:8080", "http://[::1]:8080"),
    ],
)
def test_an_https_or_loopback_api_is_taken(api_url: str, base: str) -> None:
    assert cli._api_url(api_url) == base


def test_naos_api_sign_follows_no_redirect(tmp_path: Path) -> None:
    password_file = tmp_path / "password"
    password_file.write_text(CHOSEN)
    seen: list[str | None] = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *_: object) -> None:
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Elsewhere)

    class Redirect(Elsewhere):
        def do_POST(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/x")
            self.end_headers()

    source = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    for server in (source, target):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status = main(
            [
                "sign",
                "GET",
                "/api/v1/runs",
                "--api",
                f"http://127.0.0.1:{source.server_port}",
                "--password-file",
                str(password_file),
            ]
        )
    finally:
        for server in (source, target):
            server.shutdown()
            server.server_close()

    assert status == 1
    assert seen == []
