"""The freeze a checkpoint asks the guest for while the runner starts copying its upper disk."""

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
