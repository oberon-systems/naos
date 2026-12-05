"""The console the web terminal shows: xterm.js, so 256 colours and 24-bit colour."""

from pathlib import Path

PACKER = Path(__file__).parents[1]
BASE = (PACKER / "base" / "naos-base.pkr.hcl").read_text()
INSTALL = (PACKER / "agents" / "files" / "install.sh").read_text()
TMUX = (PACKER / "agents" / "files" / "tmux.conf").read_text().splitlines()


def test_the_console_logs_in_as_xterm() -> None:
    assert "--noclear 115200 ttyS0 xterm-256color'" in BASE


def test_tmux_passes_the_colours_on_to_the_agents() -> None:
    assert '"$files/tmux.conf" /etc/tmux.conf' in INSTALL
    assert 'set -g default-terminal "tmux-256color"' in TMUX
    assert 'set -as terminal-features ",xterm-256color:RGB"' in TMUX
    assert "set-environment -g COLORTERM truecolor" in TMUX
