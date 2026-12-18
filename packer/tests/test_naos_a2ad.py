"""The service that serves the agent of a Run to other Runs, with this test as the runner."""

import json
import os
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

A2AD = Path(__file__).parents[1] / "agents" / "files" / "naos-a2ad"
WAIT = 15.0
# Stands in for goose: says where and how it ran, then does what the task text asks.
GOOSE = """#!/bin/sh
echo "argv=$1 $2 $3"
echo "cwd=$(pwd)"
echo "marker=$NAOS_MARKER"
echo "$4"
echo $$ > "$NAOS_PID"
case "$4" in
*SLEEP*) sleep 60 ;;
*FAIL*) printf 'alpha\n\033[31mboom\033[0m\n\n' >&2; exit 3 ;;
*BIG*) head -c 100000 /dev/zero | tr '\\0' x; printf 'END' ;;
*COLOR*) printf '\\033[1;32mgreen\\033[0m\\n' ;;
esac
"""


class Stand:
    def __init__(self, tmp: Path, agent: str = "goose", home: bool = False, **serve: int) -> None:
        self.workspace = tmp / "workspace"
        self.workspace.mkdir()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        (self.bin / "goose").write_text(GOOSE)
        (self.bin / "goose").chmod(0o755)
        profile = tmp / "profile"
        self.pid = tmp / "pid"
        profile.write_text(f"export NAOS_MARKER=from-profile NAOS_PID={self.pid}\n")
        session = tmp / "session.json"
        document: dict[str, Any] = {"agent": agent, "a2a_serve": serve}
        if not home:
            document["workspace"] = str(self.workspace)
        session.write_text(json.dumps(document))
        self.socket = tmp / "sock"
        command = [
            "node",
            str(A2AD),
            "--session",
            str(session),
            "--bin",
            str(self.bin),
            "--profile",
            str(profile),
            str(self.socket),
        ]
        self.process = subprocess.Popen(command, stdout=subprocess.DEVNULL)  # noqa: S603
        deadline = time.monotonic() + WAIT
        while not self.socket.exists():
            assert time.monotonic() < deadline, "naos-a2ad never listened"
            time.sleep(0.05)

    def exchange(self, request: bytes) -> tuple[int, Any]:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(WAIT)
            sock.connect(str(self.socket))
            sock.sendall(request)
            raw = b""
            while data := sock.recv(65536):
                raw += data
        head, _, body = raw.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(body)

    def post(self, body: bytes, version: str = "1.0") -> tuple[int, Any]:
        head = (
            f"POST / HTTP/1.1\r\nHost: agent\r\nContent-Type: application/json\r\n"
            f"A2A-Version: {version}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        )
        return self.exchange(head.encode() + body)

    def rpc(self, method: str, params: Any, version: str = "1.0") -> Any:
        body = {"jsonrpc": "2.0", "id": "alpha", "method": method, "params": params}
        status, answer = self.post(json.dumps(body).encode(), version)
        assert status == 200
        return answer

    def send(self, text: str, **message: Any) -> dict[str, Any]:
        parts: list[dict[str, Any]] = [{"text": text}]
        if "data" in message:
            parts.append({"data": message.pop("data")})
        sent = {"role": "ROLE_USER", "messageId": os.urandom(8).hex(), "parts": parts} | message
        task: dict[str, Any] = self.rpc("SendMessage", {"message": sent})["result"]["task"]
        return task

    def get(self, task_id: str) -> dict[str, Any]:
        task: dict[str, Any] = self.rpc("GetTask", {"id": task_id})["result"]
        return task

    def until(self, task_id: str, done: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        deadline = time.monotonic() + WAIT
        while not done(task := self.get(task_id)):
            assert time.monotonic() < deadline, task
            time.sleep(0.05)
        return task

    def ended(self, task_id: str) -> dict[str, Any]:
        return self.until(task_id, lambda task: state(task) not in {"WORKING", "SUBMITTED"})

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(WAIT)


def state(task: dict[str, Any]) -> str:
    return str(task["status"]["state"]).removeprefix("TASK_STATE_")


def output(task: dict[str, Any]) -> str:
    return str(task["artifacts"][0]["parts"][0]["text"])


def note(task: dict[str, Any]) -> str:
    return str(task["status"]["message"]["parts"][0]["text"])


@pytest.fixture
def stand(tmp_path: Path) -> Iterator[Stand]:
    stand = Stand(tmp_path, max_tasks=2, task_timeout_seconds=30)
    yield stand
    stand.stop()


def test_the_card_names_the_agent_and_its_limits(stand: Stand) -> None:
    request = (
        b"GET /.well-known/agent-card.json HTTP/1.1\r\nHost: agent\r\nConnection: close\r\n\r\n"
    )
    status, card = stand.exchange(request)

    assert status == 200
    assert card["name"] == "naos-goose"
    assert card["metadata"] == {"max_tasks": 2, "task_timeout_seconds": 30}
    assert card["supportedInterfaces"][0]["url"] == "vsock://2:5000/"


def test_a_task_runs_the_agent_headless_in_the_workspace(stand: Stand) -> None:
    task = stand.send("review alpha", data={"files": ["beta.py"]})
    done = stand.ended(task["id"])
    said = output(done)

    assert state(task) in {"SUBMITTED", "WORKING"}
    assert state(done) == "COMPLETED" and done["metadata"]["exitCode"] == 0
    assert "argv=run --no-session -t" in said
    assert f"cwd={stand.workspace}" in said
    assert "marker=from-profile" in said
    assert said.index("Another agent, in another Naos Run") < said.index("review alpha")
    assert '{"files":["beta.py"]}' in said


def test_a_run_without_a_workspace_runs_its_tasks_at_home(tmp_path: Path) -> None:
    stand = Stand(tmp_path, home=True)
    try:
        done = stand.ended(stand.send("hi")["id"])
    finally:
        stand.stop()

    assert f"cwd={Path.home()}" in output(done)


def test_a_task_whose_agent_fails_fails(stand: Stand) -> None:
    done = stand.ended(stand.send("FAIL please")["id"])

    assert state(done) == "FAILED"
    assert note(done) == "exited with 3: boom" and done["metadata"]["exitCode"] == 3


def test_a_task_past_its_time_is_ended_with_its_children(stand: Stand) -> None:
    task = stand.send("SLEEP please", metadata={"timeoutSeconds": 1})
    done = stand.ended(task["id"])
    pid = int(stand.pid.read_text())

    assert state(done) == "FAILED" and note(done) == "timed out after 1 seconds"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_cancel_ends_a_working_task_and_a_waiting_one(stand: Stand) -> None:
    working = stand.send("SLEEP first")["id"]
    stand.until(working, lambda task: state(task) == "WORKING")
    waiting = stand.send("second")
    refused = stand.send("third")
    queued = stand.rpc("CancelTask", {"id": waiting["id"]})["result"]
    canceled = stand.rpc("CancelTask", {"id": working})["result"]
    again = stand.rpc("CancelTask", {"id": working})

    assert state(waiting) == "SUBMITTED"
    assert state(refused) == "REJECTED" and note(refused) == "2 tasks are open already"
    assert state(queued) == "CANCELED" and state(canceled) == "CANCELED"
    assert again["error"]["code"] == -32002
    assert state(stand.get(waiting["id"])) == "CANCELED"


def test_a_message_sent_again_is_the_same_task(stand: Stand) -> None:
    message = {"role": "ROLE_USER", "messageId": "a2atask_alpha", "parts": [{"text": "hi"}]}
    first = stand.rpc("SendMessage", {"message": message})["result"]["task"]
    second = stand.rpc("SendMessage", {"message": message})["result"]["task"]

    assert first["id"] == second["id"]


def test_the_output_is_the_tail_without_terminal_escapes(stand: Stand) -> None:
    big = stand.ended(stand.send("BIG please")["id"])
    colored = stand.ended(stand.send("COLOR please")["id"])

    assert len(output(big)) == 64 * 1024 and output(big).endswith("xEND")
    assert big["artifacts"][0]["metadata"]["truncated"] is True
    assert "green" in output(colored) and "\x1b" not in output(colored)


@pytest.mark.parametrize(
    ("method", "params", "code"),
    [
        ("GetTask", {"id": "task_none"}, -32001),
        ("ListTasks", {}, -32601),
        ("SendMessage", {"message": {"parts": [{"data": {}}]}}, -32602),
        ("SendMessage", [], -32602),
    ],
)
def test_a_bad_call_is_refused(stand: Stand, method: str, params: Any, code: int) -> None:
    assert stand.rpc(method, params)["error"]["code"] == code


def test_a_bad_request_is_refused(stand: Stand) -> None:
    assert stand.rpc("GetTask", {"id": "x"}, version="0.3")["error"]["code"] == -32009
    assert stand.post(b"not json")[1]["error"]["code"] == -32700
    assert stand.post(b"x" * (1024 * 1024 + 1))[0] == 413


def test_a_task_larger_than_a_prompt_is_rejected(stand: Stand) -> None:
    task = stand.send("y" * (121 * 1024))

    assert state(task) == "REJECTED" and note(task) == "the task is larger than one prompt can be"


def test_an_agent_the_image_lacks_takes_no_task(tmp_path: Path) -> None:
    stand = Stand(tmp_path, agent="kiro")
    try:
        task = stand.send("hi")
    finally:
        stand.stop()

    assert state(task) == "REJECTED" and note(task) == "this image has no agent 'kiro'"


@pytest.mark.parametrize(("dropped", "ok"), [("", True), ("--yolo", False)])
def test_the_build_check_finds_a_flag_an_agent_lost(tmp_path: Path, dropped: str, ok: bool) -> None:
    flags = [
        "--no-session",
        "--text",
        "--print",
        "--dangerously-skip-permissions",
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
        "--prompt",
        "--skip-trust",
        "--allowed-mcp-server-names",
        "--yolo",
        "--auto",
    ]
    for agent in ("goose", "claude", "codex", "gemini", "kimi", "opencode", "pi"):
        help_text = " ".join(flag for flag in flags if flag != dropped)
        (tmp_path / agent).write_text(f"#!/bin/sh\necho '{help_text}'\n")
        (tmp_path / agent).chmod(0o755)

    command = ["node", str(A2AD), "--check", "--bin", str(tmp_path)]
    checked = subprocess.run(  # noqa: S603
        command,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (checked.returncode == 0) is ok
    assert ("gemini names no --yolo" in checked.stderr) is not ok
