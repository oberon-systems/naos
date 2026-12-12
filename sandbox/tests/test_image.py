"""What the sandbox build installs, starts and states in its manifest."""

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).parents[1]
FILES = ROOT / "files"
BUILD = (ROOT / "naos-sandbox.pkr.hcl").read_text()
INSTALL = (FILES / "install.sh").read_text()
SEAL = (FILES / "seal.sh").read_text()
EGRESS = (FILES / "naos-egress").read_text()


def test_the_manifest_tags_a_sandbox_image_with_no_agents() -> None:
    assert '\\"tags\\": [\\"sandbox\\"]' in BUILD
    assert "agents" not in BUILD.split('post-processor "shell-local"')[1]


def test_docker_compose_and_the_a2a_agent_start_at_boot() -> None:
    for package in ("docker", "docker-cli-compose", "python3", "socat", "busybox-static"):
        assert f" {package}" in INSTALL
    for service in ("naos-grow", "naos-egress", "docker", "naos-sandboxd"):
        assert f"rc-update add {service} default" in INSTALL
    assert "rc-update del naos-probe default" in INSTALL


def test_every_way_in_but_the_a2a_port_is_sealed() -> None:
    assert "rc-update del sshd default" in SEAL
    assert "passwd -l root" in SEAL
    assert "iface lo inet loopback" in SEAL


def test_docker_and_its_containers_go_through_the_runner_proxy() -> None:
    daemon = json.loads((FILES / "daemon.json").read_text())
    client = json.loads((FILES / "docker-config.json").read_text())

    assert daemon["proxies"]["https-proxy"] == "http://127.0.0.1:3128"
    assert client["proxies"]["default"]["httpsProxy"] == "http://172.17.0.1:3128"
    assert '"VSOCK-CONNECT:2:$port"' in EGRESS


def _egress_port(session: str, tmp_path: Path) -> str:
    start = EGRESS.index("egress_port() {")
    body = EGRESS[start : EGRESS.index("\n}\n", start) + 2]
    config = tmp_path / "session"
    config.write_text(session)
    script = f"session_config={config}\n{body}\negress_port"
    return subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", script], capture_output=True, text=True, check=True
    ).stdout.strip()


def test_the_egress_port_comes_from_the_session(tmp_path: Path) -> None:
    assert _egress_port('{"role": "sandbox", "egress_port": 4242}', tmp_path) == "4242"
    assert _egress_port('{"role": "sandbox"}', tmp_path) == ""
    assert _egress_port('{"egress_port": "4242; reboot"}', tmp_path) == ""
