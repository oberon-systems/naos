"""The commands both installers take, read without a network or a change to the host."""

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
