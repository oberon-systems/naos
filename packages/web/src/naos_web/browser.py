from dataclasses import dataclass

from naos_web.client import Row
from naos_web.terminal import LIVE


@dataclass(frozen=True)
class BrowserView:
    stream: str
    path: str
    live: bool
    state: str


def policy_of(run: Row) -> str | None:
    policy: str | None = run["spec"].get("browser", {}).get("policy")
    return policy


def view(run_id: str, status: str) -> BrowserView:
    live = status in LIVE
    if live:
        state = "connecting"
    elif status == "PENDING":
        state = "not started"
    else:
        state = "the Run is over"
    return BrowserView(
        stream=f"/runs/{run_id}/browser/ws",
        path=f"/api/v1/runs/{run_id}/browser",
        live=live,
        state=state,
    )
