"""The managed settings of Claude Code and the Flightdeck marketplace install.sh builds."""

import json
import re
from pathlib import Path

FILES = Path(__file__).parents[1] / "agents" / "files"
SETTINGS = json.loads((FILES / "claude" / "managed-settings.json").read_text())
STATE = json.loads((FILES / "claude" / "claude.json").read_text())
MARKETPLACE = json.loads((FILES / "claude" / "marketplace.json").read_text())
INSTALL = (FILES / "install.sh").read_text()
PINS = (FILES.parent / "pins.auto.pkrvars.hcl").read_text()


def test_flightdeck_opens_only_with_its_command() -> None:
    options = SETTINGS["pluginConfigs"]["flightdeck@naos"]["options"]
    assert options == {"openOnStart": False, "statusLine": False}


def test_only_the_marketplace_of_the_image_is_known_and_enabled() -> None:
    assert SETTINGS["enabledPlugins"] == {"flightdeck@naos": True}
    assert list(SETTINGS["extraKnownMarketplaces"]) == [MARKETPLACE["name"]]
    source = SETTINGS["extraKnownMarketplaces"]["naos"]["source"]
    assert source["source"] == "directory"
    assert f"marketplace={source['path']}\n" in INSTALL
    assert [plugin["name"] for plugin in MARKETPLACE["plugins"]] == ["flightdeck"]
    assert MARKETPLACE["plugins"][0]["source"] == "./plugins/flightdeck"
    assert '"$marketplace/plugins/flightdeck"' in INSTALL


def test_flightdeck_is_pinned_to_a_full_commit() -> None:
    commit = re.search(r'^flightdeck_commit *= *"(.*)"$', PINS, re.MULTILINE)
    assert commit is not None
    assert re.fullmatch("[0-9a-f]{40}", commit.group(1))
    assert '"FETCH_HEAD^{commit}")" = "$FLIGHTDECK_COMMIT"' in INSTALL


def test_claude_code_starts_without_its_onboarding() -> None:
    assert STATE["hasCompletedOnboarding"] is True
    assert STATE["customApiKeyResponses"]["approved"] == ["naos-placeholder"]
    assert '"$files/claude/claude.json" "$home/.claude.json"' in INSTALL
