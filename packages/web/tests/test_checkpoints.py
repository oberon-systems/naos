import copy
import html
import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from stub_api import CHECKPOINTS, MERGES, MNTPOL, RUNS, WRITES, checkpoint

RUN = "run_9f21c4"
WAITING = "run_5be317"
HX = {"HX-Request": "true"}


@pytest.fixture(autouse=True)
def fresh_writes() -> Iterator[None]:
    WRITES.clear()
    yield
    WRITES.clear()


def _text(markup: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", markup)).strip())


def _header(body: str) -> str:
    start = body.index('id="run-header"')
    return body[start : body.index("</header>", start)]


# The stub's runs are put back after every test, so the row is changed where it lies.
def _started(**spec: object) -> None:
    row = next(row for row in RUNS if row["id"] == RUN)
    row["spec"] = row["spec"] | {"mounts": {"policy": MNTPOL}} | spec


def _entries() -> list[dict[str, object]]:
    return [
        {"path": "first.txt", "change": "created", "kind": "file", "size": 6, "mode": 0o644},
        {
            "path": "second.txt",
            "change": "created",
            "kind": "file",
            "size": 7,
            "mode": 0o644,
            "skipped_before": True,
        },
        {"path": "Makefile", "change": "modified", "kind": "file", "size": 9, "sensitive": True},
    ]


def _waiting(**fields: object) -> None:
    CHECKPOINTS[RUN] = [
        checkpoint(1, "applied", 600, entries=_entries()[:1], report=_report(["first.txt"])),
        checkpoint(2, "waiting", 60, entries=_entries(), **fields),
    ]


def _report(applied: list[str]) -> dict[str, list[str]]:
    return {"applied": applied, "skipped": [], "exported": [], "backed_up": []}


def test_merge_now_names_why_a_run_without_a_writable_workspace_cannot_merge(
    client: TestClient,
) -> None:
    header = _text(_header(client.get(f"/runs/{RUN}").text))

    assert "Merge now Merge now is not available The run has no writable workspace" in header


@pytest.mark.parametrize(
    ("spec", "image", "reason"),
    [
        ({"merge": {"policy": "never"}}, "naos-agents", "merge policy is never"),
        ({}, "naos-agents-old", "cannot freeze its disk"),
    ],
)
def test_merge_now_names_the_policy_or_image_that_refuses_it(
    client: TestClient,
    spec: dict[str, object],
    image: str,
    reason: str,
) -> None:
    _started(image={"id": image, "digest": "sha256:" + "0" * 64}, **spec)

    header = _text(_header(client.get(f"/runs/{RUN}").text))

    assert reason in header
    assert f'href="/runs/{RUN}/checkpoint"' not in _header(client.get(f"/runs/{RUN}").text)


def test_merge_now_asks_first_then_opens_the_new_checkpoint(
    client: TestClient,
) -> None:
    _started()
    assert f'hx-get="/runs/{RUN}/checkpoint"' in _header(client.get(f"/runs/{RUN}").text)

    asked = _text(client.get(f"/runs/{RUN}/checkpoint", headers=HX).text)
    sent = client.post(f"/runs/{RUN}/checkpoint", headers=HX).text

    assert "Merge now? run_9f21c4 \u2715 Merge the changes of run_9f21c4 into alpha" in asked
    assert "the audit keeps who asked for it" in asked
    assert [("POST", f"/runs/{RUN}/checkpoints", {}, None)] == WRITES
    assert "Checkpoint 1 · requested" in _text(sent)
    assert f'hx-get="/runs/{RUN}/checkpoints/1" hx-trigger="every 2s"' in sent
    assert "Checkpoint 1 is still open: decide it first." in _text(_header(sent))


def test_a_post_without_htmx_lands_on_the_checkpoint(
    client: TestClient,
) -> None:
    _started()

    answer = client.post(f"/runs/{RUN}/checkpoint", follow_redirects=False)

    assert answer.status_code == 303
    assert answer.headers["location"] == f"/runs/{RUN}/checkpoints/1"


def test_a_refused_checkpoint_shows_the_api_words(
    client: TestClient,
) -> None:
    _started()
    _waiting()

    answer = client.post(f"/runs/{RUN}/checkpoint", headers=HX)

    assert "Refused: the Run already has a checkpoint open." in _text(answer.text)


def test_a_waiting_checkpoint_leaves_out_what_was_left_out_before(
    client: TestClient,
) -> None:
    _started()
    _waiting()

    body = client.get(f"/runs/{RUN}/changes", headers=HX).text
    text = _text(body)

    assert "Changes · checkpoint 2" in text
    assert "Checkpoint 2 · waiting for your decision · merge policy ask" in text
    assert "second.txt left out before" in text
    assert "LEFT OUT BEFORE · 1 second.txt" in text
    assert "1 of 3 paths selected 1 sensitive left out · 1 left out before · the run keeps" in text
    assert f'href="/runs/{RUN}/checkpoints/2/merge?touched=1&amp;path=first.txt"' in body
    assert f'href="/runs/{RUN}/checkpoints/2/merge/reject?' in body
    assert "Reject checkpoint" in text
    assert "CHECKPOINTS · 2 #2 waiting 3 changed · waiting for a decision" in text
    assert f'data-stream="/runs/{RUN}/checkpoints/2/changes/0/content/ws"' in body


def test_a_ticked_path_left_out_before_is_merged_into_the_checkpoint(
    client: TestClient,
) -> None:
    _started()
    _waiting()
    query = "touched=1&path=first.txt&path=second.txt"

    asked = _text(client.get(f"/runs/{RUN}/checkpoints/2/merge?{query}", headers=HX).text)
    form = HX | {"Content-Type": "application/x-www-form-urlencoded"}
    sent = _text(client.post(f"/runs/{RUN}/checkpoints/2/merge", content=query, headers=form).text)

    assert "Merge 2 paths? run_9f21c4 \u2715 Apply 2 paths to alpha?" in asked
    assert [
        (
            "POST",
            f"/runs/{RUN}/checkpoints/2/merge",
            {"paths": ["first.txt", "second.txt"], "resolutions": {}},
            None,
        )
    ] == WRITES
    assert "Checkpoint 2 · decision sent · runner alpha is applying it" in sent


def test_rejecting_a_checkpoint_keeps_the_run_going(
    client: TestClient,
) -> None:
    _started()
    _waiting()

    asked = _text(client.get(f"/runs/{RUN}/checkpoints/2/merge/reject", headers=HX).text)
    done = _text(client.post(f"/runs/{RUN}/checkpoints/2/merge/reject", headers=HX).text)

    assert (
        "Reject checkpoint 2? run_9f21c4 \u2715 Leave alpha as it is and close checkpoint 2?"
        in asked
    )
    assert [("POST", f"/runs/{RUN}/checkpoints/2/reject", {}, None)] == WRITES
    assert "Checkpoint 2 rejected Nothing reached alpha. The run keeps going." in done
    assert "Merge now Merge now is not available" not in done


@pytest.mark.parametrize(
    ("status", "fields", "banner"),
    [
        (
            "applied",
            {"entries": _entries(), "report": _report(["first.txt"])},
            "Checkpoint 2 applied · 1 applied · 0 skipped · 0 exported · 0 backed up "
            "The changes are in alpha. The run keeps going.",
        ),
        (
            "failed",
            {"reason": "the guest did not freeze its disk in time"},
            "Checkpoint 2 failed · the guest did not freeze its disk in time Nothing reached "
            "alpha. The run keeps going. Merge now asks for a new checkpoint",
        ),
        (
            "collecting",
            {},
            "Checkpoint 2 · collecting The agent's disk was frozen and copied; runner alpha is "
            "reading the changes from the copy.",
        ),
    ],
)
def test_a_closed_or_collecting_checkpoint_shows_its_outcome_and_the_history(
    client: TestClient,
    status: str,
    fields: dict[str, object],
    banner: str,
) -> None:
    _started()
    _waiting()
    CHECKPOINTS[RUN][1] = checkpoint(2, status, 60, **fields)

    text = _text(client.get(f"/runs/{RUN}/changes", headers=HX).text)

    assert banner in text
    assert "CHECKPOINTS · 2 #2" in text
    assert "#1 applied 1 changed" in text


def test_an_earlier_checkpoint_opens_from_its_link(
    client: TestClient,
) -> None:
    _started()
    _waiting()

    text = _text(client.get(f"/runs/{RUN}/checkpoints/1", headers=HX).text)

    assert "Checkpoint 1 applied · 1 applied" in text


def test_the_final_merge_leaves_out_what_a_checkpoint_left_out(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge = copy.deepcopy(MERGES[WAITING])
    merge["entries"][2]["skipped_before"] = True
    monkeypatch.setitem(MERGES, WAITING, merge)

    body = client.get(f"/runs/{WAITING}/changes", headers=HX).text
    text = _text(body)

    assert "docs/notes.md left out before" in text
    assert "8 of 11 paths selected 2 sensitive left out · 1 left out before · 1 rejected" in text
    assert 'name="path" value="docs/notes.md"' not in body
    assert "Merge nothing" in text


def test_a_finished_run_offers_no_merge_now(client: TestClient) -> None:
    header = _header(client.get(f"/runs/{WAITING}").text)

    assert "Merge now" not in header
