"""The freeze a checkpoint asks the guest for while the runner starts copying its upper disk."""

import subprocess
from pathlib import Path

FILES = Path(__file__).parents[1] / "agents" / "files"
BUILD = (FILES.parent / "naos-agents.pkr.hcl").read_text()
INSTALL = (FILES / "install.sh").read_text()
HANDLER = (FILES / "naos-resize.sh").read_text()


def test_the_control_port_handler_has_the_fsfreeze_it_needs() -> None:
    assert "util-linux-misc" in INSTALL
    assert '"$files/naos-resize.sh" /usr/local/bin/naos-resize' in INSTALL
    assert "rc-update add naos-resize default" in INSTALL


def test_a_frozen_disk_thaws_by_itself_when_the_runner_goes_quiet() -> None:
    freeze = HANDLER.index('fsfreeze -f "$upper"')
    wait = HANDLER.index("read -r -t $((until - SECONDS))")
    thaw = HANDLER.index('fsfreeze -u "$upper"')
    assert HANDLER.index('sync -f "$upper"') < freeze < wait < thaw


def test_a_viewer_taking_the_console_has_tmux_paint_it_again() -> None:
    assert "tmux refresh-client -t /dev/hvc0" in HANDLER


def test_the_manifest_tells_the_api_the_image_can_checkpoint() -> None:
    assert '\\"checkpoint\\": true' in BUILD


def _clock(line: str, tmp_path: Path) -> str:
    start = HANDLER.index("clock() {")
    body = HANDLER[start : HANDLER.index("\n}\n", start) + 2]
    told = tmp_path / "told"
    fake = tmp_path / "date"
    fake.write_text(f'#!/bin/sh\nprintf "%s " "$@" >> {told}\n')
    fake.chmod(0o755)
    command = ["/bin/bash", "-c", f'{body}\nclock "$1"', "clock", line]
    subprocess.run(command, env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, check=True)  # noqa: S603
    return told.read_text() if told.exists() else ""


def test_a_resumed_guest_takes_the_time_the_runner_tells_it(tmp_path: Path) -> None:
    assert _clock('{"clock":1797000000}', tmp_path) == "-s @1797000000 "


def test_a_clock_line_without_a_number_sets_nothing(tmp_path: Path) -> None:
    assert _clock('{"clock":"soon; reboot"}', tmp_path) == ""


def test_the_manifest_tags_the_image_as_an_agent_image() -> None:
    assert '\\"tags\\": [\\"agent\\"]' in BUILD
