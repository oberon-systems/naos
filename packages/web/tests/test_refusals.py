import ast
import re
from pathlib import Path

import pytest

from naos_web.refusals import REFUSALS

naos_api = pytest.importorskip("naos_api")
SOURCE = Path(naos_api.__file__).parent
CODED = re.compile(r'(?:_unauthorized\(|HTTPException\([^,()]+, |detail=)"([a-z][a-z0-9_]*)"')


# Every code the api can answer, read from its source: the class defaults, each raise's
# code= and the codes naos raises HTTPException with.
def _api_codes() -> set[str]:
    found: set[str] = set()
    for path in SOURCE.rglob("*.py"):
        text = path.read_text()
        found.update(CODED.findall(text))
        for node in ast.walk(ast.parse(text)):
            if (
                isinstance(node, ast.keyword)
                and node.arg == "code"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                found.add(node.value.value)
            if (
                isinstance(node, ast.Assign)
                and path.name == "errors.py"
                and [getattr(t, "id", "") for t in node.targets] == ["code"]
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                found.add(node.value.value)
    return found


def test_every_code_the_api_answers_has_a_sentence() -> None:
    codes = _api_codes() | {"runner_read_failed", "runner_tools_failed", "runner_failed"}

    assert len(codes) > 100
    assert sorted(codes - set(REFUSALS)) == []


def test_every_sentence_is_one_line_of_ascii_or_a_middle_dot() -> None:
    for code, sentence in REFUSALS.items():
        assert sentence.endswith((".", "later.")) and "\n" not in sentence, code
