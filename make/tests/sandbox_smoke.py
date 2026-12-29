"""Smoke test of the sandbox image: boot it without a network and call its A2A agent over vsock."""

import http.client
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

A2A_PORT = 5000
# busybox-static has no httpd; nc answers one request at a time, which is all the smoke sends.
REPLY = r"HTTP/1.0 200 OK\r\nContent-Length: 11\r\n\r\nsandbox-ok\n"
COMPOSE = f"""\
services:
  web:
    build: .
    command:
      - /bin/busybox
      - sh
      - -c
      - "while :; do printf '{REPLY}' | busybox nc -l -p 8080; done"
    ports: ["8080:8080"]
"""
DOCKERFILE = """\
FROM scratch
COPY busybox /bin/busybox
"""


def fail(message: str) -> None:
    sys.exit(f"sandbox smoke: {message}")


class Vsock(http.client.HTTPConnection):
    def __init__(self, cid: int) -> None:
        super().__init__("sandbox", timeout=600)
        self.cid = cid

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect((self.cid, A2A_PORT))


class Agent:
    def __init__(self, cid: int) -> None:
        self.cid = cid

    def get(self, path: str) -> Any:
        connection = Vsock(self.cid)
        try:
            connection.request("GET", path)
            return json.loads(connection.getresponse().read())
        finally:
            connection.close()

    def call(self, method: str, params: dict[str, Any]) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        connection = Vsock(self.cid)
        try:
            connection.request("POST", "/", body, {"Content-Type": "application/json"})
            answer = json.loads(connection.getresponse().read())
        finally:
            connection.close()
        if "error" in answer:
            fail(f"{method} answered {answer['error']}")
        return answer["result"]

    def send(self, data: dict[str, Any], wait: bool = True) -> dict[str, Any]:
        message = {
            "role": "ROLE_USER",
            "messageId": secrets.token_hex(4),
            "parts": [{"data": data}],
        }
        params = {"message": message, "configuration": {"returnImmediately": not wait}}
        task: dict[str, Any] = self.call("SendMessage", params)["task"]
        return task

    def run(self, *argv: str, timeout: int = 300) -> str:
        task = self.send({"skill": "exec", "argv": list(argv), "timeout_seconds": timeout})
        output = "".join(part.get("text", "") for part in task["artifacts"][0]["parts"])
        if task["status"]["state"] != "TASK_STATE_COMPLETED":
            fail(f"{argv} ended {task['status']['state']}:\n{output}")
        return output


class Egress:
    """Stands in for the runner's proxy: records each request line and refuses it."""

    def __init__(self) -> None:
        self.server = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        self.server.bind((socket.VMADDR_CID_ANY, socket.VMADDR_PORT_ANY))
        self.server.listen()
        self.port: int = self.server.getsockname()[1]
        self.lines: list[str] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            client, _ = self.server.accept()
            with client:
                self.lines.append(client.recv(4096).split(b"\r\n", 1)[0].decode())
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")


def tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        fail(f"{name} is required")
        raise AssertionError
    return path


def boot(image: Path, work: Path, cid: int, egress_port: int) -> subprocess.Popen[bytes]:
    overlay = work / "overlay.qcow2"
    create = [tool("qemu-img"), "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(image)]
    subprocess.run([*create, str(overlay), "8G"], check=True)  # noqa: S603
    session = work / "session.json"
    session.write_text(json.dumps({"role": "sandbox", "egress_port": egress_port, "max_jobs": 4}))
    return subprocess.Popen(  # noqa: S603
        [
            tool("qemu-system-x86_64"), "-nodefaults", "-no-user-config", "-machine", "q35",
            "-accel", "kvm", "-cpu", "host", "-smp", "2", "-m", "2048M", "-display", "none",
            "-nic", "none", "-drive", f"file={overlay},if=virtio,format=qcow2",
            "-serial", "null", "-serial", f"file:{work / 'boot.log'}",
            "-fw_cfg", f"name=opt/naos/session,file={session}",
            "-device", f"vhost-vsock-pci,guest-cid={cid}",
        ],
        start_new_session=True,
    )  # fmt: skip


def wait_card(agent: Agent, qemu: subprocess.Popen[bytes], work: Path) -> dict[str, Any]:
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if qemu.poll() is not None:
            fail(f"qemu exited with {qemu.returncode}")
        try:
            card: dict[str, Any] = agent.get("/.well-known/agent-card.json")
            return card
        except OSError:
            time.sleep(2)
    sys.stderr.write((work / "boot.log").read_text(errors="replace")[-4000:])
    fail("naos-sandboxd never answered")
    raise AssertionError


def check(agent: Agent, egress: Egress) -> None:
    print(
        "sandbox smoke: docker",
        agent.run("docker", "version", "--format", "{{.Server.Version}}").strip(),
    )
    size = int(agent.run("df", "-k", "/").splitlines()[1].split()[1])
    if size < 6 * 1024 * 1024:
        fail(f"the root filesystem was not grown to the disk: {size} KiB")

    agent.run("sh", "-c", "mkdir -p /srv/web && cp /bin/busybox.static /srv/web/busybox")
    agent.run("sh", "-c", f"cat > /srv/web/Dockerfile <<'EOF'\n{DOCKERFILE}EOF")
    agent.run("sh", "-c", f"cat > /srv/web/compose.yaml <<'EOF'\n{COMPOSE}EOF")
    agent.run(
        "docker", "compose", "--project-directory", "/srv/web", "up", "-d", "--build", "--wait"
    )
    for _ in range(30):
        reply = agent.send({"skill": "http", "port": 8080, "path": "/index.html"})
        if reply["status"]["state"] == "TASK_STATE_COMPLETED":
            break
        time.sleep(1)
    answer = reply["artifacts"][0]["parts"][0]["data"]
    if (answer["status"], answer["body"]) != (200, "sandbox-ok\n"):
        fail(f"the compose service answered {answer}")
    print("sandbox smoke: an offline compose service answered over A2A")

    curl = agent.send({"skill": "exec", "argv": ["curl", "-sS", "-m", "20", "https://example.com"]})
    if curl["status"]["state"] != "TASK_STATE_FAILED":
        fail("https reached the network around the runner's proxy")
    if "CONNECT example.com:443 HTTP/1.1" not in egress.lines:
        fail(f"the proxy never saw the request, it saw {egress.lines}")
    print("sandbox smoke: egress goes to the runner over vsock")

    task = agent.send({"skill": "exec", "argv": ["sleep", "300"]}, wait=False)
    canceled = agent.call("CancelTask", {"id": task["id"]})
    if canceled["status"]["state"] != "TASK_STATE_CANCELED":
        fail(f"the cancel ended {canceled['status']['state']}")
    release = agent.send({"skill": "read_file", "path": "/etc/alpine-release"})
    print("sandbox smoke: alpine", release["artifacts"][0]["parts"][0]["text"].strip())


def main() -> None:
    image = Path(sys.argv[1]).resolve()
    if not image.is_file():
        fail(f"no sandbox image at {image}, build it with: make -C images sandbox")
    if not os.access("/dev/vhost-vsock", os.R_OK | os.W_OK):
        fail("/dev/vhost-vsock is not usable, see docs/host/vhost-vsock.md")
    egress = Egress()
    cid = secrets.randbelow((1 << 31) - 1000) + 1000
    with tempfile.TemporaryDirectory(prefix="naos-sandbox-") as work:
        qemu = boot(image, Path(work), cid, egress.port)
        try:
            agent = Agent(cid)
            card = wait_card(agent, qemu, Path(work))
            print("sandbox smoke: card of", card["name"], [skill["id"] for skill in card["skills"]])
            check(agent, egress)
        finally:
            qemu.terminate()
            qemu.wait(30)
    print("sandbox smoke: ok")


if __name__ == "__main__":
    main()
