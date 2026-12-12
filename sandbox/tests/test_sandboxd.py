"""naos-sandboxd: the A2A agent inside a sandbox, served over TCP here instead of vsock."""

import importlib.machinery
import importlib.util
import json
import socket
import threading
import time
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

FILES = Path(__file__).parents[1] / "files"


def _module() -> ModuleType:
    loader = importlib.machinery.SourceFileLoader("naos_sandboxd", str(FILES / "naos-sandboxd"))
    spec = importlib.util.spec_from_loader("naos_sandboxd", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


sandboxd = _module()


class Client:
    def __init__(self, url: str) -> None:
        self.url = url
        self.ids = 0

    def raw(self, body: bytes, headers: dict[str, str] | None = None) -> dict[str, Any]:
        request = urllib.request.Request(  # noqa: S310
            self.url, data=body, headers={"Content-Type": "application/json"} | (headers or {})
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            answer: dict[str, Any] = json.loads(response.read())
            return answer

    def call(self, method: str, params: Any, **headers: str) -> dict[str, Any]:
        self.ids += 1
        body = {"jsonrpc": "2.0", "id": self.ids, "method": method, "params": params}
        return self.raw(json.dumps(body).encode(), headers)

    def send(self, data: dict[str, Any], wait: bool = True) -> dict[str, Any]:
        message = {"role": "ROLE_USER", "messageId": "m1", "parts": [{"data": data}]}
        params = {"message": message, "configuration": {"returnImmediately": not wait}}
        task: dict[str, Any] = self.call("SendMessage", params)["result"]["task"]
        return task

    def until(self, task_id: str, *states: str) -> dict[str, Any]:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            task: dict[str, Any] = self.call("GetTask", {"id": task_id})["result"]
            if task["status"]["state"] in states:
                return task
            time.sleep(0.05)
        raise AssertionError(f"{task_id} never reached {states}")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@pytest.fixture
def client(tmp_path: Path) -> Iterator[Client]:
    session = tmp_path / "session.json"
    session.write_text(json.dumps({"max_jobs": 2, "job_timeout": 5, "output_bytes": 64}))
    sandbox = sandboxd.Sandbox(tmp_path / "state", sandboxd.limits(session))
    server = sandboxd.Server(("127.0.0.1", 0), socket.AF_INET, sandbox)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield Client(f"http://127.0.0.1:{server.server_address[1]}/")
    server.shutdown()
    server.server_close()


def _text(task: dict[str, Any]) -> str:
    return "".join(part.get("text", "") for part in task["artifacts"][0]["parts"])


def test_the_agent_card_names_the_skills_and_the_limits(client: Client) -> None:
    with urllib.request.urlopen(f"{client.url}.well-known/agent-card.json") as response:  # noqa: S310
        card = json.loads(response.read())

    assert [skill["id"] for skill in card["skills"]] == ["exec", "read_file", "http"]
    assert card["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC"
    assert card["metadata"] == {"max_jobs": 2, "job_timeout": 5, "output_bytes": 64}


def test_an_exec_completes_with_its_output_exit_code_and_stdin(
    client: Client, tmp_path: Path
) -> None:
    task = client.send(
        {"skill": "exec", "argv": ["sh", "-c", 'cat; echo "$GREETING from ${PWD##*/}"']}
        | {"cwd": str(tmp_path), "env": {"GREETING": "hello"}, "stdin": "piped\n"}
    )

    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert task["metadata"]["exitCode"] == 0
    assert _text(task) == f"piped\nhello from {tmp_path.name}\n"


def test_the_runner_proxy_is_in_the_environment(client: Client) -> None:
    task = client.send({"skill": "exec", "argv": ["sh", "-c", "echo $https_proxy"]})

    assert _text(task) == "http://127.0.0.1:3128\n"


def test_a_failing_exec_fails_and_the_output_keeps_its_tail(client: Client) -> None:
    task = client.send({"skill": "exec", "argv": ["sh", "-c", "seq 1 100; exit 3"]})

    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert task["metadata"]["exitCode"] == 3
    output = task["artifacts"][0]
    assert output["metadata"]["bytes"] == 292
    assert len(_text(task)) == 64
    assert _text(task).endswith("99\n100\n")
    assert Path(output["metadata"]["path"]).read_text().startswith("1\n2\n")


def test_a_task_returned_at_once_works_until_it_is_canceled(client: Client) -> None:
    task = client.send({"skill": "exec", "argv": ["sleep", "30"]}, wait=False)
    assert task["status"]["state"] == "TASK_STATE_WORKING"

    canceled = client.call("CancelTask", {"id": task["id"]})["result"]

    assert canceled["status"]["state"] == "TASK_STATE_CANCELED"
    assert client.until(task["id"], "TASK_STATE_CANCELED")["metadata"]["exitCode"] == -15
    again = client.call("CancelTask", {"id": task["id"]})
    assert again["error"]["code"] == -32002


def test_a_task_past_its_timeout_is_killed(client: Client) -> None:
    task = client.send({"skill": "exec", "argv": ["sleep", "30"], "timeout_seconds": 1})

    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert task["status"]["message"]["parts"][0]["text"] == "timed out after 1 seconds"


def test_jobs_past_the_limit_are_rejected(client: Client) -> None:
    for _ in range(2):
        client.send({"skill": "exec", "argv": ["sleep", "30"]}, wait=False)

    task = client.send({"skill": "exec", "argv": ["true"]})

    assert task["status"]["state"] == "TASK_STATE_REJECTED"
    assert "2 jobs are running already" in task["status"]["message"]["parts"][0]["text"]


@pytest.mark.parametrize(
    "data",
    [
        {"skill": "exec", "argv": []},
        {"skill": "exec", "argv": "ls"},
        {"skill": "exec", "argv": ["ls"], "cwd": "tmp"},
        {"skill": "exec", "argv": ["ls"], "env": {"A": 1}},
        {"skill": "exec", "argv": ["ls"], "timeout_seconds": 6},
        {"skill": "exec", "argv": ["/no/such/program"]},
        {"skill": "read_file", "path": "relative"},
        {"skill": "http", "port": 0},
        {"skill": "http", "port": 80, "path": "/a b"},
        {"skill": "http", "port": 80, "method": "TRACE"},
        {"skill": "teleport"},
    ],
)
def test_a_bad_task_is_rejected(client: Client, data: dict[str, Any]) -> None:
    assert client.send(data)["status"]["state"] == "TASK_STATE_REJECTED"


def test_a_file_is_read_as_text_or_base64_from_an_offset(client: Client, tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("alpha beta")
    (tmp_path / "blob").write_bytes(b"\xff\xfe\x00")

    text = client.send({"skill": "read_file", "path": str(tmp_path / "notes.txt"), "offset": 6})
    blob = client.send({"skill": "read_file", "path": str(tmp_path / "blob")})

    assert text["artifacts"][0]["parts"][0]["text"] == "beta"
    assert text["artifacts"][0]["metadata"] == {"bytes": 10, "from": 6, "read": 4}
    assert blob["artifacts"][0]["parts"][0]["raw"] == "//4A"
    assert client.send({"skill": "read_file", "path": str(tmp_path)})["status"]["state"] == (
        "TASK_STATE_REJECTED"
    )


def test_http_reaches_a_service_inside_the_sandbox(client: Client) -> None:
    class Service(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            body = f"{self.path} {self.headers['X-Alpha']}".encode()
            self.send_response(201)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    port = _free_port()
    service = HTTPServer(("127.0.0.1", port), Service)
    threading.Thread(target=service.serve_forever, daemon=True).start()
    try:
        task = client.send(
            {"skill": "http", "port": port, "path": "/health", "headers": {"X-Alpha": "beta"}}
        )
    finally:
        service.shutdown()

    answer = task["artifacts"][0]["parts"][0]["data"]
    assert (answer["status"], answer["body"], answer["truncated"]) == (201, "/health beta", False)


def test_a_closed_port_rejects_the_http_task(client: Client) -> None:
    task = client.send({"skill": "http", "port": _free_port()})

    assert task["status"]["state"] == "TASK_STATE_REJECTED"


def test_protocol_errors_are_json_rpc_errors(client: Client) -> None:
    assert client.call("GetTask", {"id": "task_none"})["error"]["code"] == -32001
    assert client.call("Teleport", {})["error"]["code"] == -32601
    assert client.call("GetTask", [])["error"]["code"] == -32602
    assert client.call("SendMessage", {"message": {}})["error"]["code"] == -32602
    assert client.raw(b"{nope")["error"]["code"] == -32700
    assert client.call("ListTasks", {}, **{"A2A-Version": "0.3"})["error"]["code"] == -32009


@pytest.mark.parametrize("length", ["Content-Length: 1048577\r\n", ""])
def test_a_body_without_length_or_too_large_is_refused(client: Client, length: str) -> None:
    port = int(client.url.rsplit(":", 1)[1].strip("/"))
    with socket.create_connection(("127.0.0.1", port), timeout=10) as stream:
        stream.sendall(f"POST / HTTP/1.1\r\nHost: sandbox\r\n{length}\r\n".encode())
        status = stream.recv(64).split(b" ")[1]

    assert status == b"413"


def test_tasks_are_listed(client: Client) -> None:
    first = client.send({"skill": "exec", "argv": ["true"]})

    listed = client.call("ListTasks", {})["result"]["tasks"]

    assert [task["id"] for task in listed] == [first["id"]]
    assert listed[0]["artifacts"] == []


def test_session_limits_fall_back_to_the_defaults(tmp_path: Path) -> None:
    (tmp_path / "session").write_text(json.dumps({"max_jobs": 0, "job_timeout": True}))

    assert sandboxd.limits(tmp_path / "session") == sandboxd.DEFAULTS
    assert sandboxd.limits(tmp_path / "missing") == sandboxd.DEFAULTS
