"""The service that shares the gate port of a Run, with this test as the runner behind the port."""

import json
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

MCPD = Path(__file__).parents[1] / "agents" / "files" / "naos-mcpd"
MAX_LINE = 1024 * 1024
WAIT = 10.0
# Stands in for socat: pipes its stdio to the socket of the test, as socat does to the port.
PORT = """
import socket, sys, threading
port = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
def send():
    while data := sys.stdin.buffer.raw.read(65536):
        port.sendall(data)
    port.shutdown(socket.SHUT_WR)
threading.Thread(target=send, daemon=True).start()
while data := port.recv(65536):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
"""


class Lines:
    def __init__(self, sock: socket.socket) -> None:
        sock.settimeout(WAIT)
        self.sock = sock
        self.reader = sock.makefile("rb")

    def text(self, line: str) -> None:
        self.sock.sendall(line.encode() + b"\n")

    def send(self, message: Any) -> None:
        self.text(json.dumps(message))

    def raw(self) -> str:
        return self.reader.readline().decode()

    def read(self) -> Any:
        return json.loads(self.raw())

    def quiet(self) -> bool:
        self.sock.settimeout(0.3)
        try:
            return not self.sock.recv(1, socket.MSG_PEEK)
        except TimeoutError:
            return True
        finally:
            self.sock.settimeout(WAIT)

    def closed(self) -> bool:
        try:
            return self.raw() == ""
        except ConnectionResetError:
            return True


class Stand:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(WAIT)
        self.start()

    def start(self) -> None:
        port = str(self.listener.getsockname()[1])
        command = ["node", str(MCPD), str(self.path), sys.executable, "-c", PORT, port]
        self.process = subprocess.Popen(command, stderr=subprocess.DEVNULL)  # noqa: S603
        self.runner = Lines(self.listener.accept()[0])
        # An empty line ends whatever the service before it left half written.
        assert self.runner.raw() == "\n"

    def client(self) -> Lines:
        deadline = time.monotonic() + WAIT
        while True:
            sock = socket.socket(socket.AF_UNIX)
            try:
                sock.connect(str(self.path))
                return Lines(sock)
            except OSError:
                sock.close()
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    def stop(self) -> None:
        self.process.kill()
        self.process.wait(WAIT)


@pytest.fixture
def stand(tmp_path: Path) -> Iterator[Stand]:
    stand = Stand(tmp_path / "sock")
    yield stand
    stand.stop()
    stand.listener.close()


def call(request_id: Any, method: str = "tools/list", **fields: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, **fields}


def answer(request: dict[str, Any], result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


def initialize(stand: Stand, client: Lines) -> None:
    client.send(call(0, "initialize"))
    stand.runner.send(answer(stand.runner.read(), {}))
    assert client.read() == {"jsonrpc": "2.0", "id": 0, "result": {}}


def test_clients_with_the_same_ids_get_their_own_answers(stand: Stand) -> None:
    first, second = stand.client(), stand.client()
    first.send(call(1, params={"of": "first"}))
    one = stand.runner.read()
    second.send(call(1, params={"of": "second"}))
    two = stand.runner.read()
    assert one["id"] != two["id"]

    stand.runner.send(answer(two, two["params"]))
    stand.runner.send(answer(one, one["params"]))

    assert first.read() == {"jsonrpc": "2.0", "id": 1, "result": {"of": "first"}}
    assert second.read() == {"jsonrpc": "2.0", "id": 1, "result": {"of": "second"}}
    assert first.quiet() and second.quiet()


@pytest.mark.parametrize("request_id", ["1", 1, 0, "", 12345678901234567890])
def test_an_answer_carries_the_id_of_its_request(stand: Stand, request_id: Any) -> None:
    client = stand.client()
    client.send(call(request_id))
    sent = stand.runner.read()
    assert isinstance(sent["id"], str) and 0 < len(sent["id"]) <= 128
    stand.runner.send({"jsonrpc": "2.0", "id": sent["id"], "error": {"code": -1, "message": "a"}})
    back = client.read()
    assert back["error"] == {"code": -1, "message": "a"}
    assert back["id"] == request_id and type(back["id"]) is type(request_id)


def test_nothing_but_the_id_changes(stand: Stand) -> None:
    client = stand.client()
    body = '"a":12345678901234567890,"b":1.0,"c":-0,"d":1e400,"__proto__":{"e":"\\u044f"}'
    client.text(
        '{"jsonrpc":"2.0","id":7,"method":"tools/call","run_id":"x","params":{' + body + "}}"
    )
    sent = stand.runner.raw()
    assert '"a":12345678901234567890,"b":1.0,"c":-0,"d":1e400,"__proto__":{"e":' in sent
    request = json.loads(sent)
    assert request["run_id"] == "x"
    assert request["params"]["__proto__"] == {"e": "\u044f"}
    stand.runner.text(f'{{"jsonrpc":"2.0","id":"{request["id"]}","result":{{{body}}}}}')
    assert '"a":12345678901234567890,"b":1.0,"c":-0,"d":1e400,"__proto__":{"e":' in client.raw()


def test_every_initialized_client_hears_a_change(stand: Stand) -> None:
    first, second, new = stand.client(), stand.client(), stand.client()
    initialize(stand, first)
    initialize(stand, second)
    changed = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
    stand.runner.send(changed)
    assert first.read() == changed
    assert second.read() == changed
    assert new.quiet()


def test_a_client_cancels_only_its_own_request(stand: Stand) -> None:
    first, second = stand.client(), stand.client()
    first.send(call(1))
    one = stand.runner.read()
    second.send(call(1))
    two = stand.runner.read()

    def cancel(client: Lines, request_id: int) -> None:
        params = {"requestId": request_id, "reason": "a"}
        method = "notifications/cancelled"
        client.send({"jsonrpc": "2.0", "method": method, "params": params})

    cancel(second, 1)
    assert stand.runner.read()["params"] == {"requestId": two["id"], "reason": "a"}
    cancel(first, 2)
    cancel(first, 1)
    assert stand.runner.read()["params"]["requestId"] == one["id"]
    stand.runner.send(answer(one, {}))
    assert first.read()["id"] == 1
    cancel(first, 1)
    first.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert stand.runner.read() == {"jsonrpc": "2.0", "method": "notifications/initialized"}


def test_a_message_the_runner_could_not_answer_is_answered_here(stand: Stand) -> None:
    client, other = stand.client(), stand.client()
    for line, request_id, code in [
        ("{", None, -32700),
        ("[]", None, -32600),
        ('"text"', None, -32600),
        ("null", None, -32600),
        ('{"id":1,"method":"ping"}', None, -32600),
        ('{"jsonrpc":"2.0","id":null,"method":"ping"}', None, -32600),
        ('{"jsonrpc":"2.0","id":{},"method":"ping"}', None, -32600),
        ('{"jsonrpc":"2.0","id":3,"result":{}}', 3, -32600),
    ]:
        client.text(line)
        reply = client.read()
        assert (reply["id"], reply["error"]["code"]) == (request_id, code), line
    client.text("")
    client.send(call(4))
    assert stand.runner.read()["method"] == "tools/list"
    assert other.quiet()


def test_a_client_that_sends_too_long_a_line_leaves_alone(stand: Stand) -> None:
    long, rewritten, other = stand.client(), stand.client(), stand.client()
    long.sock.sendall(b"a" * (MAX_LINE + 1))
    assert long.closed()
    # It fits as it was sent, and the longer id of the service would push it past the limit.
    frame = json.dumps(call(1, params={"a": ""}), separators=(",", ":"))
    fill = "a" * (MAX_LINE - len(frame))
    rewritten.text(json.dumps(call(1, params={"a": fill}), separators=(",", ":")))
    assert rewritten.closed()
    other.send(call(1))
    request = stand.runner.read()
    assert "params" not in request
    stand.runner.send(answer(request, {}))
    assert other.read()["id"] == 1


def test_large_messages_pass_both_ways(stand: Stand) -> None:
    client = stand.client()
    text = "\u044f" * 200_000
    client.sock.sendall(
        json.dumps(call(1, params={"a": text}), ensure_ascii=False).encode() + b"\n"
    )
    request = stand.runner.read()
    assert request["params"]["a"] == text
    stand.runner.send(answer(request, {"a": text * 5}))
    assert client.read()["result"]["a"] == text * 5


def test_an_answer_to_a_client_that_left_reaches_nobody(stand: Stand) -> None:
    gone, other = stand.client(), stand.client()
    gone.send(call(1))
    request = stand.runner.read()
    gone.reader.close()
    gone.sock.close()
    other.send(call(1))
    mine = stand.runner.read()
    stand.runner.send(answer(request, "gone"))
    stand.runner.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "a"}})
    stand.runner.text("half a line")
    stand.runner.send(answer(mine, "mine"))
    assert other.read()["result"] == "mine"
    assert other.quiet()


def test_a_client_that_ends_its_input_still_gets_its_answer(stand: Stand) -> None:
    client = stand.client()
    client.send(call(1))
    request = stand.runner.read()
    client.sock.shutdown(socket.SHUT_WR)
    time.sleep(0.2)
    stand.runner.send(answer(request, {}))
    assert client.read()["id"] == 1
    assert client.closed()


def test_a_client_that_ended_its_input_waits_for_a_repeated_id_too(stand: Stand) -> None:
    client = stand.client()
    client.send(call(1))
    client.send(call(1))
    one, two = stand.runner.read(), stand.runner.read()
    client.sock.shutdown(socket.SHUT_WR)
    time.sleep(0.2)
    stand.runner.send(answer(two, "two"))
    assert client.read()["result"] == "two"
    stand.runner.send(answer(one, "one"))
    assert client.read()["result"] == "one"
    assert client.closed()


def test_a_closed_port_ends_the_service_and_its_clients(stand: Stand) -> None:
    client = stand.client()
    client.send(call(1))
    stand.runner.read()
    stand.runner.reader.close()
    stand.runner.sock.close()
    assert client.closed()
    assert stand.process.wait(WAIT) != 0


def test_a_restarted_service_takes_no_answer_meant_for_the_one_before(stand: Stand) -> None:
    client = stand.client()
    client.send(call(1))
    old = stand.runner.read()
    stand.stop()
    assert client.closed()
    time.sleep(0.01)
    stand.start()
    again = stand.client()
    again.send(call(1))
    new = stand.runner.read()
    assert new["id"] != old["id"]
    stand.runner.send(answer(old, "old"))
    stand.runner.send(answer(new, "new"))
    assert again.read()["result"] == "new"
