import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).parents[1] / "kickstart.sh"
SUM = "ab" * 32
RELEASES = """[
  {"tag_name": "runner-9.9.9"},
  {"tag_name": "image-2.0.0"},
  {"tag_name": "image-1.0.0"}
]"""
CURL = r"""#!/bin/bash
url=""; posted=""; out=""
while [ $# -gt 0 ]; do
    case "$1" in
    --data-binary) posted="$2"; shift ;;
    -o) out="$2"; shift ;;
    -H | -w | -X) shift ;;
    http*) url="$1" ;;
    esac
    shift
done
case "$url" in
*/releases\?*) cat "$FAKE/releases" ;;
*/image-2.0.0/SHA256SUMS) cat "$FAKE/sums" ;;
*/image-2.0.0/naos-agents-2.0.0.json) cat "$FAKE/manifest" >"$out" ;;
*/api/v1/images)
    if [ -n "$posted" ]; then printf '%s' "$posted" >"$FAKE/posted"; else cat "$FAKE/images"; fi
    ;;
*) echo "unexpected $url" >&2; exit 22 ;;
esac
"""
GIT = "#!/bin/bash\necho git@github.com:alpha/beta.git\n"
SIGN = "#!/bin/bash\necho 'X-Signature: 00'\n"


@pytest.fixture
def stand(tmp_path: Path) -> Path:
    fake = tmp_path / "fake"
    for folder in (fake, tmp_path / "bin", tmp_path / "root/docker", tmp_path / "root/.venv/bin"):
        folder.mkdir(parents=True)
    (tmp_path / "local").mkdir()
    (tmp_path / "local/admin").write_text("admin-password-0001")
    (tmp_path / "root/docker/.env").write_text("NAOS_BIND=127.0.0.1\nNAOS_API_PORT=8080\n")
    (tmp_path / "root/.venv/bin/python").symlink_to(sys.executable)
    (tmp_path / "root/.venv/bin/naos-api").write_text(SIGN)
    (tmp_path / "root/.venv/bin/naos-api").chmod(0o755)
    for name, body in (("curl", CURL), ("git", GIT)):
        (tmp_path / "bin" / name).write_text(body)
        (tmp_path / "bin" / name).chmod(0o755)
    (fake / "releases").write_text(RELEASES)
    (fake / "sums").write_text(f"{SUM}  naos-agents-2.0.0.qcow2\n{'cd' * 32}  other.qcow2\n")
    (fake / "images").write_text("[]")
    return tmp_path


def _register(stand: Path) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{stand / 'bin'}:{os.environ['PATH']}",
        "ROOT": str(stand / "root"),
        "LOCAL": str(stand / "local"),
        "FAKE": str(stand / "fake"),
    }
    return subprocess.run(  # noqa: S603
        ["/bin/bash", str(SCRIPT), "image"], env=env, capture_output=True, text=True, check=False
    )


def test_a_stand_registers_the_newest_release_through_the_api(stand: Path) -> None:
    done = _register(stand)

    assert done.returncode == 0, done.stderr
    release = "https://github.com/alpha/beta/releases/download/image-2.0.0"
    assert json.loads((stand / "fake/posted").read_text()) == {
        "id": "naos-agents-2.0.0",
        "version": "2.0.0",
        "digest": f"sha256:{SUM}",
        "url": f"{release}/naos-agents-2.0.0.qcow2",
    }


def _release_manifest(stand: Path, listed: str | None = None) -> dict[str, Any]:
    manifest: dict[str, Any] = {"sha256": SUM, "console": "hvc0", "agents": [{"name": "goose"}]}
    text = json.dumps(manifest)
    (stand / "fake/manifest").write_text(text)
    listed = listed or hashlib.sha256(text.encode()).hexdigest()
    with (stand / "fake/sums").open("a") as sums:
        sums.write(f"{listed}  naos-agents-2.0.0.json\n")
    return manifest


def test_the_release_manifest_goes_with_the_image(stand: Path) -> None:
    manifest = _release_manifest(stand)

    done = _register(stand)

    assert done.returncode == 0, done.stderr
    assert json.loads((stand / "fake/posted").read_text())["manifest"] == manifest


def test_a_manifest_off_its_checksum_stops_the_start(stand: Path) -> None:
    _release_manifest(stand, listed="ef" * 32)

    done = _register(stand)

    assert done.returncode != 0
    assert "does not match" in done.stderr
    assert not (stand / "fake/posted").exists()


def test_a_catalog_with_other_images_still_gets_the_newest(stand: Path) -> None:
    other = "cd" * 32
    (stand / "fake/images").write_text(f'[{{"id": "image_alpha", "digest": "sha256:{other}"}}]')

    assert _register(stand).returncode == 0
    assert json.loads((stand / "fake/posted").read_text())["id"] == "naos-agents-2.0.0"


def test_the_newest_release_already_in_the_catalog_is_not_posted_again(stand: Path) -> None:
    (stand / "fake/images").write_text(f'[{{"id": "image_alpha", "digest": "sha256:{SUM}"}}]')

    assert _register(stand).returncode == 0
    assert not (stand / "fake/posted").exists()


def test_a_release_without_its_checksum_stops_the_start(stand: Path) -> None:
    (stand / "fake/sums").write_text(f"{SUM}  other.qcow2\n")

    done = _register(stand)

    assert done.returncode != 0
    assert "is not listed in" in done.stderr
    assert not (stand / "fake/posted").exists()


FILL = r"""
eval "$(sed -n '/^master_key() {/,/^}/p; /^fill_secret_key() {/,/^}/p' "$1")"
env_file="$2"
fill_secret_key
"""


def _fill(env_file: Path) -> tuple[str, str]:
    done = subprocess.run(  # noqa: S603
        ["/bin/bash", "-euc", FILL, "fill", str(SCRIPT), str(env_file)],
        capture_output=True,
        text=True,
        check=True,
    )
    return env_file.read_text(), done.stdout + done.stderr


@pytest.mark.parametrize("empty", ["", "NAOS_SECRET_KEYS=\nNAOS_SECRET_KID=k1\n"])
def test_the_secret_key_is_made_once_and_never_printed(tmp_path: Path, empty: str) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"NAOS_BIND=127.0.0.1\n{empty}NAOS_LAST=1\n")

    filled, said = _fill(env_file)
    settings = dict(line.split("=", 1) for line in filled.splitlines())
    key = json.loads(settings["NAOS_SECRET_KEYS"])[settings["NAOS_SECRET_KID"]]

    assert len(bytes.fromhex(key)) == 32
    assert filled.count("NAOS_SECRET_") == 2
    assert (settings["NAOS_BIND"], settings["NAOS_LAST"]) == ("127.0.0.1", "1")
    assert key not in said and "NAOS_SECRET_KEYS" in said
    assert _fill(env_file) == (filled, "")
