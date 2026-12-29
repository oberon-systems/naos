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
ROLE = (FILES / "naos-runlevel").read_text()
CHROMIUM = (FILES / "naos-chromium").read_text()
PLAYWRIGHT = (FILES / "naos-playwright").read_text()
BRIDGE = (FILES / "naos-bridge").read_text()


def test_the_manifest_tags_a_sandbox_image_with_no_agents() -> None:
    assert '\\"tags\\": [\\"sandbox\\"]' in BUILD
    assert "agents" not in BUILD.split('post-processor "shell-local"')[1]


def test_the_role_starts_docker_and_the_a2a_agent_or_the_browser() -> None:
    for package in ("docker", "docker-cli-compose", "python3", "socat", "busybox-static"):
        assert f" {package}" in INSTALL
    for package in ("chromium", "nodejs", "npm", "font-dejavu"):
        assert f" {package}" in INSTALL
    for service in ("naos-grow", "naos-egress"):
        assert f"rc-update add {service} default" in INSTALL
    for service in ("docker", "naos-sandboxd"):
        assert f"rc-update add {service} sandbox" in INSTALL
    for service in ("naos-chromium", "naos-playwright", "naos-bridge"):
        assert f"rc-update add {service} browser" in INSTALL
    assert 'rc-update -s add default "$role"' in INSTALL
    assert "::wait:/usr/local/sbin/naos-runlevel" in INSTALL
    assert "rc-update del naos-probe default" in INSTALL
    assert "browser) exec /sbin/openrc browser ;;" in ROLE
    assert "*) exec /sbin/openrc sandbox ;;" in ROLE
    assert "need naos-playwright" in BRIDGE
    assert "need naos-chromium" in PLAYWRIGHT


def _role(session: str, tmp_path: Path) -> str:
    start = ROLE.index("role() {")
    body = ROLE[start : ROLE.index("\n}\n", start) + 2]
    config = tmp_path / "session"
    config.write_text(session)
    script = f"session_config={config}\n{body}\nrole"
    return subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", script], capture_output=True, text=True, check=True
    ).stdout.strip()


def test_the_role_comes_from_the_session(tmp_path: Path) -> None:
    assert _role('{"role": "browser", "egress_port": 4242}', tmp_path) == "browser"
    assert _role('{"role": "sandbox"}', tmp_path) == "sandbox"
    assert _role('{"role": "browser; reboot"}', tmp_path) == ""


def test_the_browser_runs_as_its_user_and_listens_on_loopback_only() -> None:
    for script in (CHROMIUM, PLAYWRIGHT):
        assert "command_user=browser:browser" in script
    assert "--remote-debugging-address" not in CHROMIUM
    assert "--user-data-dir=/run/naos-browser/profile" in CHROMIUM
    assert "--proxy-server=http://127.0.0.1:3128" in CHROMIUM
    assert "--disable-gpu" in CHROMIUM
    assert "--host 127.0.0.1 --port 8931" in PLAYWRIGHT
    assert "--cdp-endpoint http://127.0.0.1:9222" in PLAYWRIGHT
    assert "--caps" not in PLAYWRIGHT
    assert "bridge 5001 8931 && bridge 5002 9222" in BRIDGE
    assert "--user browser" in BRIDGE
    assert "adduser -D -H -h /run/naos-browser -s /sbin/nologin browser" in INSTALL


def test_playwright_mcp_is_pinned_by_the_lock_and_checked_at_build() -> None:
    package = json.loads((FILES / "npm" / "package.json").read_text())
    lock = json.loads((FILES / "npm" / "package-lock.json").read_text())
    version = package["dependencies"]["@playwright/mcp"]

    assert lock["packages"]["node_modules/@playwright/mcp"]["version"] == version
    assert all(entry.get("integrity") for name, entry in lock["packages"].items() if name)
    assert "npm ci --omit=dev --no-audit --no-fund --ignore-scripts" in INSTALL
    assert 'python3 "$files/naos-browser-check" /etc/init.d/naos-chromium' in INSTALL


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
