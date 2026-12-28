"""The upgrade of a stack whose database is PostgreSQL 17, with docker and curl stubbed."""

import hashlib
import os
import pty
import re
import select
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "release" / "install-stack.sh"
GIB = 1048576
MOVE = "--migrate-postgres"

# Scripts for /db run on the real files of the test; what docker attaches to stdin is read whole.
DOCKER = r"""#!/bin/sh
printf '%s\n' "$*" | tr '\n' ' ' >>"$STATE/calls"
echo >>"$STATE/calls"
[ -z "${FAIL:-}" ] || ! printf '%s' "$*" | grep -q -- "$FAIL" || exit 1
dump() { printf -- '--\n-- PostgreSQL database dump complete\n--\n'; }
case "$*" in
"compose version --short") echo 2.40.0 ;;
"compose ps -q") echo 1 ;;
"compose exec -T db "*) cat >/dev/null; dump ;;
"compose exec "* | "compose run "*) cat >/dev/null ;;
"run --rm "*) for last; do :; done; sh -euc "$(printf '%s' "$last" | sed "s|/db|$DB|g")" ;;
"run -d --name naos-db-new "*)
    mkdir -p "$DB/18.new/docker"
    echo 18 >"$DB/18.new/docker/PG_VERSION"
    ;;
"inspect "*) echo true ;;
"exec naos-db-old sh -c pg_dump"*) dump ;;
"exec -i naos-db-new "*) if grep -q gexec; then echo "${ROWS_AFTER:-public.runs|3}"; fi ;;
"exec -i "*) cat >/dev/null; echo "public.runs|3" ;;
esac
"""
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
*/healthz) ;;
*/compose.yaml) cp "$SOURCE/compose.yaml" "$out" ;;
*/env.example) cp "$SOURCE/.env.example" "$out" ;;
*/SHA256SUMS) (cd "$(dirname "$out")" && sha256sum compose.yaml env.example) >"$out" ;;
*) exit 1 ;;
esac
"""
DU = '#!/bin/sh\nprintf "%s\\t/db\\n" "$SIZE"\n'
DF = """#!/bin/sh
for last; do :; done
free=104857600
[ "$last" != "$DB" ] || free="$DB_FREE"
printf 'Filesystem 1024-blocks Used Available Capacity Mounted\\n/dev/alpha 1 1 %s 1%% /\\n' "$free"
"""


class Stack:
    """An installed stack in a home of its own, and the installer of release 0.9.0."""

    def __init__(self, home: Path, version: str) -> None:
        self.home = home
        self.dir = home / ".config/naos/stack"
        self.db = home / ".local/share/naos/stack"
        self.bin = home / "bin"
        (self.dir / "secrets").mkdir(parents=True)
        self.db.mkdir(parents=True)
        self.bin.mkdir()
        for name, text in {
            "docker": DOCKER,
            "curl": CURL,
            "du": DU,
            "df": DF,
            "ss": "#!/bin/sh\n",
            "sleep": "#!/bin/sh\n",
        }.items():
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        if version == "18":
            (self.db / "18/docker").mkdir(parents=True)
            (self.db / "18/docker/PG_VERSION").write_text("18\n")
        elif version:
            (self.db / "base").mkdir()
            (self.db / "PG_VERSION").write_text(f"{version}\n")
        self.old_compose = "# the version before\n"
        (self.dir / "compose.yaml").write_text(self.old_compose)
        (self.dir / "secrets/enrollment").write_text("placeholder")
        digest = hashlib.sha256(b"placeholder").hexdigest()
        (self.dir / ".env").write_text(
            f"NAOS_BIND=127.0.0.1\nNAOS_API_PORT=8080\nNAOS_WEB_PORT=8000\nNAOS_DB_DATA={self.db}\n"
            f"NAOS_DB_PASSWORD=placeholder\nNAOS_RUNNER_ENROLLMENT_TOKEN_SHA256={digest}\n"
            'NAOS_ALLOWED_MOUNT_ROOTS=["/srv/alpha"]\nNAOS_SECRET_KEYS={"k1":"placeholder"}\n'
            'NAOS_WEB_ALLOWED_HOSTS=["*"]\n'
        )
        script = SCRIPT.read_text()
        for name, value in {"release": "0.9.0", "image": "0.9.0", "image_sha256": "0" * 64}.items():
            script = script.replace(f"\nstamped_{name}=\n", f"\nstamped_{name}={value}\n")
        self.script = home / "install-stack.sh"
        self.script.write_text(script)
        self.args = ["update", "--release", "0.9.0", "--no-systemd"]

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "TMPDIR": str(self.home),
            "STATE": str(self.home),
            "DB": str(self.db),
            "SOURCE": str(ROOT / "docker"),
            "SIZE": str(GIB),
            "DB_FREE": str(100 * GIB),
            **extra,
        }

    # The way `curl | sh` runs it: the script itself is the stdin of every command in it.
    def piped(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["/bin/sh", "-s", "--", *self.args, *args],
            input=self.script.read_text(),
            env=self.env(**extra),
            capture_output=True,
            text=True,
            check=False,
            start_new_session=True,
            timeout=60,
        )

    def answered(self, answer: str) -> tuple[int, str]:
        master, slave = pty.openpty()
        os.write(master, f"{answer}\n".encode())
        with subprocess.Popen(  # noqa: S603
            ["setsid", "--ctty", "--wait", "/bin/sh", str(self.script), *self.args],  # noqa: S607
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.env(),
        ) as process:
            os.close(slave)
            output = b""
            while True:
                if not select.select([master], [], [], 30)[0]:
                    os.close(master)
                    pytest.fail(f"the installer waits for more input: {output.decode()}")
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
            code = process.wait(timeout=60)
        os.close(master)
        return code, output.decode()

    def calls(self) -> list[str]:
        file = self.home / "calls"
        return file.read_text().splitlines() if file.exists() else []

    def first(self, part: str) -> int:
        return next(i for i, call in enumerate(self.calls()) if part in call)

    def untouched(self) -> bool:
        changing = ("compose stop", "compose pull", "compose up", "run -d", "compose run")
        return (
            (self.dir / "compose.yaml").read_text() == self.old_compose
            and not (self.dir / "compose.yaml.prev").exists()
            and not (self.dir / "backups").exists()
            and not any(call.startswith(changing) for call in self.calls())
        )

    def moved(self) -> bool:
        return (
            (self.db / "18/docker/PG_VERSION").read_text() == "18\n"
            and (self.db / "17/docker/PG_VERSION").read_text() == "17\n"
            and (self.db / "17/docker/base").is_dir()
            and sorted(path.name for path in self.db.iterdir()) == ["17", "18"]
        )


@pytest.fixture
def stack(tmp_path: Path) -> Stack:
    return Stack(tmp_path, "17")


def test_the_installer_and_compose_name_the_same_postgres() -> None:
    major = re.search(r"^pg_major=(\d+)$", SCRIPT.read_text(), re.MULTILINE)
    image = re.search(r"image: postgres:(\d+)", (ROOT / "docker/compose.yaml").read_text())

    assert major
    assert image
    assert major[1] == image[1]


def test_the_flag_moves_the_database_and_prints_the_time(stack: Stack) -> None:
    done = stack.piped(MOVE)

    assert done.returncode == 0, done.stderr
    assert "the database is 1024 MiB, so the move takes about 1 to 4 minutes" in done.stdout
    assert "every table holds as many rows as before" in done.stdout
    assert stack.moved()
    assert len(list((stack.dir / "backups").glob("naos-*.sql"))) == 1
    steps = [
        "compose pull",
        "compose stop",
        "--name naos-db-old",
        "exec naos-db-old sh -c pg_dump",
        "stop -t 300 naos-db-old",
        "--name naos-db-new",
        "stop -t 300 naos-db-new",
        "mv ",
        "compose up -d --wait db",
        "naos-api migrate",
        "register-image",
    ]
    assert [stack.first(step) for step in steps] == sorted(stack.first(step) for step in steps)


@pytest.mark.parametrize("args", [[], ["--yes"]])
def test_without_a_terminal_the_flag_is_required(stack: Stack, args: list[str]) -> None:
    done = stack.piped(*args)

    assert done.returncode != 0
    assert "Pass --migrate-postgres to do it; nothing was changed" in done.stderr
    assert stack.untouched()


@pytest.mark.parametrize("answer", ["y", ""])
def test_the_question_names_the_time_and_yes_moves(stack: Stack, answer: str) -> None:
    code, output = stack.answered(answer)

    assert code == 0, output
    assert "move the database now, in about 1 to 4 minutes? [Y/n]" in output
    assert stack.moved()


def test_a_no_changes_nothing(stack: Stack) -> None:
    code, output = stack.answered("n")

    assert code != 0
    assert "the database was not moved and nothing was changed" in output
    assert stack.untouched()


@pytest.mark.parametrize(
    "extra",
    [
        {"FAIL": "exec naos-db-old sh -c pg_dump"},
        {"FAIL": "-d --name naos-db-new"},
        {"FAIL": "stop -t 300 naos-db-new"},
        {"FAIL": "naos-api migrate"},
        {"ROWS_AFTER": "public.runs|2"},
    ],
    ids=["dump", "new-server", "load", "migrate", "rows"],
)
def test_a_failure_starts_the_previous_version_on_the_old_files(
    stack: Stack, extra: dict[str, str]
) -> None:
    done = stack.piped(MOVE, **extra)

    assert done.returncode != 0
    assert "the upgrade stopped before the new version started" in done.stderr
    assert (stack.dir / "compose.yaml").read_text() == stack.old_compose
    assert sorted(path.name for path in stack.db.iterdir()) == ["PG_VERSION", "base"]
    assert stack.calls()[-1] == "compose up -d --wait "


@pytest.mark.parametrize("version", ["18", ""])
def test_a_database_that_needs_no_move_is_upgraded_without_a_word(
    tmp_path: Path, version: str
) -> None:
    stack = Stack(tmp_path, version)

    done = stack.piped()

    assert done.returncode == 0, done.stderr
    assert "PostgreSQL" not in done.stdout + done.stderr
    assert not any("naos-db-" in call for call in stack.calls())


@pytest.mark.parametrize(
    ("version", "free", "error"),
    [
        ("16", 100 * GIB, "moves only 17 to 18"),
        ("17", 3 * GIB - 1, "needs 3072 MiB free"),
    ],
)
def test_what_cannot_be_moved_stops_before_any_change(
    tmp_path: Path, version: str, free: int, error: str
) -> None:
    stack = Stack(tmp_path, version)

    done = stack.piped(MOVE, DB_FREE=str(free))

    assert done.returncode != 0
    assert error in done.stderr
    assert stack.untouched()


def test_an_upgrade_cut_off_half_way_keeps_the_way_back(stack: Stack) -> None:
    (stack.dir / "compose.yaml.prev").write_text(stack.old_compose)
    (stack.dir / "compose.yaml").write_text((ROOT / "docker/compose.yaml").read_text())
    (stack.db / "18.new").mkdir()

    done = stack.piped(MOVE, FAIL="naos-api migrate")

    assert done.returncode != 0
    assert (stack.dir / "compose.yaml").read_text() == stack.old_compose
    assert sorted(path.name for path in stack.db.iterdir()) == ["PG_VERSION", "base"]


def test_images_that_cannot_be_pulled_leave_the_running_version(stack: Stack) -> None:
    done = stack.piped(MOVE, FAIL="compose pull")

    assert done.returncode != 0
    assert "cannot pull the images" in done.stderr
    assert (stack.dir / "compose.yaml").read_text() == stack.old_compose
    assert not any(call.startswith("compose stop") for call in stack.calls())
