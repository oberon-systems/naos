"""What a Run's page shows of the agent it serves and the Runs it hands tasks to."""

from dataclasses import dataclass

from naos_web import format
from naos_web.client import Row
from naos_web.new_run import policy_ref, short
from naos_web.pages import Tone
from naos_web.rows import Fact

STATE_TONE: dict[str, Tone] = {
    "submitted": "grey",
    "working": "blue",
    "completed": "green",
    "failed": "red",
    "canceled": "faint",
}


@dataclass(frozen=True)
class TaskRow:
    id: str
    way: str
    served: str
    other: str
    state: str
    tone: Tone
    age: str


@dataclass(frozen=True)
class A2aCard:
    title: str
    policy_id: str | None
    facts: list[Fact]
    tasks: list[TaskRow]


def holds(run: Row) -> bool:
    changed = any(change["kind"] == "a2a" for change in run.get("policy_history", []))
    return changed or policy_ref(run["spec"], "a2a") is not None


def _plural(count: int, word: str, words: str) -> str:
    return f"{count} {word if count == 1 else words}"


def _row(task: Row, now: int) -> TaskRow:
    return TaskRow(
        id=short(task["id"]),
        way="sent to" if task["sent"] else "served as",
        served=task["served"],
        other=task["serving_run_id"] if task["sent"] else task["run_id"],
        state=task["state"].upper(),
        tone=STATE_TONE.get(task["state"], "grey"),
        age=format.ago(task["created_at"], now),
    )


def card(held: Row, now: int) -> A2aCard | None:
    serve, peers, tasks = held["serve"], held["peers"], held["tasks"]
    if not (serve or peers or tasks):
        return None
    facts = []
    if serve:
        facts += [
            Fact("Serves", serve["name"]),
            Fact("Accepts", _plural(len(serve["accept"]), "caller policy", "caller policies")),
            Fact(
                "Limits",
                f"{serve['max_tasks']} at once \u00b7 {serve['task_timeout_seconds']} s a task",
            ),
        ]
    if peers:
        named = ", ".join(f"{peer['name']} \u2192 {peer['run']}" for peer in peers)
        facts.append(Fact("Run peers", named))
    return A2aCard(
        title=f"A2A \u00b7 serves {serve['name']}" if serve else "A2A \u00b7 run peers",
        policy_id=held["policy_id"],
        facts=facts,
        tasks=[_row(task, now) for task in tasks],
    )
