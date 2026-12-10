"""The commands the installers take, read without a network or a change to the host."""

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

RELEASE = Path(__file__).parents[1]
SCRIPTS = ["install-stack.sh", "install-runner.sh"]
# Serves another release: its script records the arguments it is started with.
CURL = r"""#!/bin/sh
out=""; url=""
while [ $# -gt 0 ]; do
    case "$1" in
    -o) out="$2"; shift ;;
    -*) ;;
    *) url="$1" ;;
    esac
    shift
done
case "$url" in
*/SHA256SUMS) (cd "$(dirname "$out")" && sha256sum install-*.sh) >"$out" ;;
*) printf '#!/bin/sh\nprintf "%%s\\n" "$@" >"$ARGS"\n' >"$out" ;;
esac
"""


def _run(tmp_path: Path, script: str, *args: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "curl").write_text(CURL)
    (bin_dir / "curl").chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "ARGS": str(tmp_path / "args"),
        "NAOS_REPO": "alpha/beta",
    }
    return subprocess.run(  # noqa: S603
        ["/bin/sh", str(RELEASE / script), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("script", SCRIPTS)
@pytest.mark.parametrize("command", ["install", "update"])
def test_install_and_update_are_commands(tmp_path: Path, script: str, command: str) -> None:
    done = _run(tmp_path, script, command, "--from-source", "--bogus")

    assert done.returncode != 0
    assert "unknown argument --bogus" in done.stderr


@pytest.mark.parametrize("script", SCRIPTS)
def test_the_help_names_every_command(tmp_path: Path, script: str) -> None:
    done = _run(tmp_path, script, "update", "--help")

    assert done.returncode == 0
    assert f"usage: {script} [install|update|doctor|uninstall] [flags]" in done.stdout


@pytest.mark.parametrize("script", SCRIPTS)
def test_from_source_takes_no_command_for_its_checkout(script: str) -> None:
    assert "'' | -* | install | update | doctor | uninstall) ;;" in (RELEASE / script).read_text()


@pytest.mark.parametrize(
    ("script", "args", "handed"),
    [
        ("install-stack.sh", ["update", "--release", "0.0.1", "--yes"], ["--yes"]),
        (
            "install-runner.sh",
            ["--release", "0.0.1", "install", "--name", "update"],
            ["--name", "update"],
        ),
    ],
)
def test_another_release_gets_no_install_or_update_command(
    tmp_path: Path, script: str, args: list[str], handed: list[str]
) -> None:
    done = _run(tmp_path, script, *args)

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "args").read_text().splitlines() == ["--release", "0.0.1", *handed]


CHECK = r"""
eval "$(sed -n '/^fail() {/,/^}/p; /^say() {/,/^}/p; /^interactive() {/,/^}/p;
    /^check_unsecured() {/,/^}/p; /^ask_unsecured() {/,/^}/p' "$1")"
unsecured="$2"; env_file="$3"; yes="$4"
ask_unsecured
check_unsecured "$unsecured"
printf '[%s]' "$unsecured"
"""


def _unsecured(tmp_path: Path, given: str, yes: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [
            "/bin/sh",
            "-euc",
            CHECK,
            "check",
            str(RELEASE / "install-runner.sh"),
            given,
            str(tmp_path / "runner.env"),
            yes,
        ],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


@pytest.mark.parametrize(
    "given", ["192.0.2.10:8765", "192.0.2.10:8765,198.51.100.7:80", "[2001:db8::1]:443"]
)
def test_an_address_list_passes_as_given(tmp_path: Path, given: str) -> None:
    done = _unsecured(tmp_path, given)

    assert (done.returncode, done.stdout) == (0, f"[{given}]"), done.stderr


@pytest.mark.parametrize(
    "given",
    [
        "localhost:8765",
        "mcp.example.com:80",
        "192.0.2.10",
        "192.0.2.10:0",
        "192.0.2.10:65536",
        "192.0.2.300:80",
        "192.0.2:80",
        "192.0.2.10:80,,",
        "[mcp.example.com]:80",
        "*:80",
    ],
)
def test_a_name_or_a_malformed_address_stops_the_install(tmp_path: Path, given: str) -> None:
    done = _unsecured(tmp_path, given)

    assert done.returncode != 0
    assert "refuses names such as localhost" in done.stderr


@pytest.mark.parametrize("yes", ["", "1"])
def test_without_a_terminal_nothing_is_asked_and_the_list_stays_empty(
    tmp_path: Path, yes: str
) -> None:
    done = _unsecured(tmp_path, "", yes)

    assert (done.returncode, done.stdout, done.stderr) == (0, "[]", "")


def _stamped(tmp_path: Path, sha256: str) -> Path:
    script = (RELEASE / "install-cli.sh").read_text()
    for name, value in [
        ("stamped_release", "0.9.0"),
        ("stamped_cli", "0.4.0"),
        ("stamped_cli_sha256_x86_64", sha256),
        ("stamped_cli_sha256_aarch64", "0" * 64),
    ]:
        script = script.replace(f"\n{name}=\n", f"\n{name}={value}\n")
    stamped = tmp_path / "install-cli.sh"
    stamped.write_text(script)
    return stamped


def _cli(
    tmp_path: Path, script: Path, *args: str, machine: str = "x86_64"
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "curl").write_text(CURL)
    (bin_dir / "uname").write_text(f"#!/bin/sh\necho {machine}\n")
    for tool in ("curl", "uname"):
        (bin_dir / tool).chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "ARGS": str(tmp_path / "args"),
        "NAOS_REPO": "alpha/beta",
    }
    return subprocess.run(  # noqa: S603
        ["/bin/sh", str(script), *args], env=env, capture_output=True, text=True, check=False
    )


# What the curl stub serves for a binary, hashed the way the release stamps it.
def _served_sha256(tmp_path: Path) -> str:
    stub = tmp_path / "stub-curl"
    stub.write_text(CURL)
    served = tmp_path / "served"
    subprocess.run(  # noqa: S603
        ["/bin/sh", str(stub), "-o", str(served), "https://example.com/naos-cli"], check=True
    )
    return hashlib.sha256(served.read_bytes()).hexdigest()


def test_the_cli_installer_names_its_commands(tmp_path: Path) -> None:
    script = RELEASE / "install-cli.sh"

    helped = _cli(tmp_path, script, "--help")
    refused = _cli(tmp_path, script, "--from-source", "--bogus")

    assert helped.returncode == 0
    assert "usage: install-cli.sh [install|update|uninstall] [flags]" in helped.stdout
    assert refused.returncode != 0
    assert "unknown argument --bogus" in refused.stderr


def test_an_unstamped_cli_installer_runs_the_release_s_own(tmp_path: Path) -> None:
    done = _cli(tmp_path, RELEASE / "install-cli.sh", "--release", "0.0.1", "--layout", "xdg")

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "args").read_text().splitlines() == ["--release", "0.0.1", "--layout", "xdg"]


def test_the_cli_of_the_release_is_checked_and_installed_then_removed(tmp_path: Path) -> None:
    script = _stamped(tmp_path, _served_sha256(tmp_path))
    binary = tmp_path / ".local" / "bin" / "naos-cli"

    installed = _cli(tmp_path, script, "--release", "0.9.0", "--layout", "xdg")

    assert installed.returncode == 0, installed.stderr
    assert binary.stat().st_mode & 0o777 == 0o755
    assert "naos-cli 0.4.0 of naos 0.9.0 installed" in installed.stdout

    removed = _cli(tmp_path, script, "uninstall", "--layout", "xdg", "--force")

    assert removed.returncode == 0, removed.stderr
    assert not binary.exists()
    assert (tmp_path / "args").read_text().splitlines() == ["logout"]


@pytest.mark.parametrize(
    ("machine", "error"), [("aarch64", "does not match"), ("riscv64", "not riscv64")]
)
def test_a_cli_that_does_not_match_its_checksum_or_machine_is_not_installed(
    tmp_path: Path, machine: str, error: str
) -> None:
    script = _stamped(tmp_path, _served_sha256(tmp_path))

    done = _cli(tmp_path, script, "--release", "0.9.0", "--layout", "xdg", machine=machine)

    assert done.returncode != 0
    assert error in done.stderr
    assert not (tmp_path / ".local" / "bin" / "naos-cli").exists()
