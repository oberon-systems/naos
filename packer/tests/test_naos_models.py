"""The settings naos-models writes for the agents that read their models from files."""

import json
import subprocess
from pathlib import Path

MODELS = Path(__file__).parents[1] / "agents" / "files" / "naos-models"
BUNDLE = """
var PREVIEW_GEMINI_MODEL = "gemini-3-pro-preview";
var PREVIEW_GEMINI_FLASH_LITE_MODEL = "none";
var DEFAULT_MODEL_CONFIGS = {
  aliases: {
    classifier: {
      extends: "base",
      modelConfig: {
        model: "flash-lite",
      }
    },
    "chat-compression-3-flash": {
      modelConfig: {
        model: "%s"
      }
    }
  },
  overrides: [{ match: { model: "chat-base", isRetry: true }, modelConfig: {} }],
  modelDefinitions: {}
};
"""


def written(tmp_path: Path, models: list[dict[str, object]]) -> Path:
    session = tmp_path / "session.json"
    session.write_text(json.dumps({"models": models}))
    command = ["node", str(MODELS), str(session), str(tmp_path)]
    subprocess.run(command, check=True)  # noqa: S603
    return tmp_path


def check(tmp_path: Path, source: str) -> subprocess.CompletedProcess[str]:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "chunk-alpha.js").write_text(source)
    (bundle / "chunk-beta.js").write_text('var OTHER_MODEL = "gemini-9";')
    command = ["node", str(MODELS), "--check-gemini", str(bundle)]
    return subprocess.run(command, capture_output=True, text=True)  # noqa: S603


def test_gemini_cli_starts_on_the_first_gemini_model_and_its_helpers_use_it(
    tmp_path: Path,
) -> None:
    models: list[dict[str, object]] = [
        {"api": "anthropic", "name": "beta-large"},
        {"api": "openai", "name": "gamma-pro", "gemini": True},
        {"api": "openai", "name": "gemini-3-pro-preview", "gemini": True},
        {"api": "openai", "name": "alpha-mini"},
    ]
    gemini = json.loads((written(tmp_path, models) / "gemini.json").read_text())

    assert gemini["model"] == {"name": "gamma-pro"}
    overrides = gemini["modelConfigs"]["customOverrides"]
    moved = {row["match"]["model"]: row["modelConfig"]["model"] for row in overrides}
    assert moved["flash-lite"] == "gamma-pro"
    assert moved["gemini-3.1-pro-preview-customtools"] == "gamma-pro"
    assert "gemini-3-pro-preview" not in moved
    assert set(moved.values()) == {"gamma-pro"}
    assert all(set(row) == {"match", "modelConfig"} for row in overrides)


def test_codex_starts_on_an_openai_model_it_can_use(tmp_path: Path) -> None:
    models: list[dict[str, object]] = [
        {"api": "openai", "name": "gamma-pro", "gemini": True},
        {"api": "openai", "name": "alpha-mini"},
    ]
    assert (written(tmp_path, models) / "codex.toml").read_text() == 'model = "alpha-mini"\n'


def test_without_a_gemini_model_gemini_cli_keeps_its_own_defaults(tmp_path: Path) -> None:
    path = written(tmp_path, [{"api": "openai", "name": "alpha-mini"}])
    assert json.loads((path / "gemini.json").read_text()) == {}


def test_the_build_check_passes_when_every_model_of_gemini_cli_is_known(
    tmp_path: Path,
) -> None:
    done = check(tmp_path, BUNDLE % "gemini-3-flash-preview")
    assert done.returncode == 0, done.stderr


def test_the_build_check_names_a_model_it_does_not_know(tmp_path: Path) -> None:
    done = check(tmp_path, BUNDLE % "gemini-9-flash")
    assert done.returncode == 1
    assert "gemini-9-flash" in done.stderr


def test_the_build_check_names_a_new_model_constant(tmp_path: Path) -> None:
    source = BUNDLE % "gemini-3-flash-preview" + 'var LATEST_GEMINI_PRO_MODEL = "gemini-9-pro";\n'
    done = check(tmp_path, source)
    assert done.returncode == 1
    assert "gemini-9-pro" in done.stderr


def test_the_build_check_fails_when_it_finds_no_models(tmp_path: Path) -> None:
    done = check(tmp_path, 'var PREVIEW_GEMINI_MODEL = "gemini-3-pro-preview";\n')
    assert done.returncode == 1
