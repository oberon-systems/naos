#!/usr/bin/env bash
set -euo pipefail

api=http://127.0.0.1:8080
web=http://127.0.0.1:8000
version="$(sed -n 's/^  version: //p' "$ROOT/images/agents/.cz.yaml")"
repo="$(git -C "$ROOT" remote get-url origin | sed -E 's#^(git@github\.com:|https://github\.com/)##; s#\.git$##')"
release="https://github.com/$repo/releases/download/image-$version"
image="naos-agents-$version.qcow2"
# NAOS_SMOKE_IMAGE names a local agents image to test instead of the released one.
local_image="${NAOS_SMOKE_IMAGE:+$(realpath -e -- "$NAOS_SMOKE_IMAGE")}"
sandbox_version="$(sed -n 's/^  version: //p' "$ROOT/images/sandbox/.cz.yaml")"
sandbox_release="https://github.com/$repo/releases/download/sandbox-$sandbox_version"
sandbox_name="naos-sandbox-$sandbox_version.qcow2"
# NAOS_SMOKE_SANDBOX names a sandbox image; the one make -C images sandbox left comes first.
local_sandbox="${NAOS_SMOKE_SANDBOX:-$ROOT/build/sandbox/$sandbox_name}"
[ -e "$local_sandbox" ] || [ -n "${NAOS_SMOKE_SANDBOX:-}" ] || local_sandbox=""
local_sandbox="${local_sandbox:+$(realpath -e -- "$local_sandbox")}"

cleanup() {
    for group in "${agent:-}" "${server:-}" "${ui:-}"; do
        if [ -n "$group" ]; then kill -- "-$group" 2>/dev/null || true; fi
    done
    if [ -n "${logs:-}" ]; then kill "$logs" 2>/dev/null || true; fi
    if [ -n "${stub:-}" ]; then kill "$stub" 2>/dev/null || true; fi
    if [ -n "${page_server:-}" ]; then kill "$page_server" 2>/dev/null || true; fi
    pkill -f -- "$TEMP_DIR/runs" 2>/dev/null || true
    rm -rf "$TEMP_DIR"
}
trap cleanup EXIT

wait_for() {
    local seconds="$1"
    shift
    until "$@"; do
        seconds=$((seconds - 1))
        if [ "$seconds" -le 0 ]; then
            echo "timed out waiting for $*" >&2
            exit 1
        fi
        sleep 1
    done
}

token() {
    "$VENV/bin/python" -c "import secrets; print(secrets.token_urlsafe(32), end='')"
}

field() {
    "$VENV/bin/python" -c "import json, sys; print(json.load(sys.stdin)['$1'])"
}

run_status() {
    acurl -fsS "$api/api/v1/runs/$run" | field status
}

booted() {
    local status
    status="$(run_status)"
    if [ "$status" = FAILED ] || grep -qs 'naos-probe fail' "$TEMP_DIR"/runs/*/boot.log; then
        echo "run $run failed to boot" >&2
        exit 1
    fi
    grep -qs naos-ready "$TEMP_DIR"/runs/*/boot.log && grep -qs 'naos-probe ok' "$TEMP_DIR"/runs/*/boot.log
}

enrolled() {
    acurl -fsS "$api/api/v1/runners" | "$VENV/bin/python" -c '
import json, sys
rows = json.load(sys.stdin)
sys.exit(0 if [(row["name"], row["status"]) for row in rows] == [("alpha", "live")] else 1)
'
}

collected() {
    local status
    status="$(run_status)"
    if [ "$status" = FAILED ]; then
        grep -e '"event":"run_failed"' -e 'reconcile action failed' "$TEMP_DIR/agent.log" >&2 || true
        fail "run $run failed while its workspace was collected"
    fi
    [ "$status" = WAITING_MERGE ] && [ "$(events workspace_collected)" -ge 1 ]
}

merge_state() {
    acurl -fsS "$api/api/v1/runs/$run/merge"
}

# Selects every mergeable path with the given resolutions, the way the operator does: through
# the web's confirm, then posting the form it renders.
decide() {
    merge_state | "$VENV/bin/python" -c '
import html, json, os, re, sys
from urllib.parse import urlencode
from urllib.request import Request, urlopen
web, run = sys.argv[2], sys.argv[3]
entries = json.load(sys.stdin)["entries"]
paths = sorted({entry["path"] for entry in entries if entry["change"] != "rejected"})
chosen = [(kind, path) for path, kind in json.loads(sys.argv[1]).items()]
query = urlencode([("touched", "1")] + [("path", path) for path in paths] + chosen)
cookie = {"Cookie": "naos_session=" + os.environ["NAOS_WEB_SESSION"]}
page = urlopen(Request(f"{web}/runs/{run}/merge?{query}", headers=cookie)).read().decode()
if "the audit keeps who decided" not in page:
    sys.exit("the merge confirm is missing")
fields = re.findall(r"<input type=\"hidden\" name=\"([^\"]+)\" value=\"([^\"]*)\">", page)
body = urlencode([(name, html.unescape(value)) for name, value in fields]).encode()
answer = urlopen(Request(f"{web}/runs/{run}/merge", data=body, headers=cookie)).read().decode()
if "role=\"alert\"" in answer:
    sys.exit("the web refused the merge decision")
' "$1" "$web" "$run"
}

conflicted() {
    [ "$(events merge_conflict)" -ge 1 ] && merge_state | "$VENV/bin/python" -c '
import json, sys
state = json.load(sys.stdin)
paths = [conflict["path"] for conflict in state["conflicts"] or []]
sys.exit(0 if state["decision"] is None and paths == ["notes.txt"] else 1)
'
}

completed() {
    local status
    status="$(run_status)"
    if [ "$status" = FAILED ]; then
        grep -e '"event":"run_failed"' -e 'reconcile action failed' "$TEMP_DIR/agent.log" >&2 || true
        fail "run $run failed while it merged"
    fi
    [ "$status" = COMPLETED ] && [ "$(events changes_archived)" -ge 1 ]
}

events() {
    grep -c "event\":\"$1\"" "$TEMP_DIR/agent.log" || true
}

first_line() {
    grep -n -m1 "event\":\"$1\"" "$TEMP_DIR/agent.log" | cut -d: -f1
}

agent_gone() {
    ! kill -0 -- "-$agent" 2>/dev/null
}

reattached() {
    [ "$(events mcp_attached)" -ge 2 ] && [ "$(events mcp_credentials_updated)" -ge 2 ]
}

workspace_tree() {
    (
        cd "$TEMP_DIR/workspaces/alpha"
        find . -type f -print0 | sort -z | xargs -0 sha256sum
        find . | sort
    ) | sha256sum
}

fail() {
    echo "$1" >&2
    echo "--- last lines of the guest console ---" >&2
    # The console carries terminal escapes that would repaint the reason printed above.
    tail -40 "${console_log:-$TEMP_DIR/console.log}" | sed 's/\x1b\[[0-9;?]*[A-Za-z]//g' | tr -d '\r\033' >&2
    echo "smoke failed: $1" >&2
    exit 1
}

# An admin call is signed for its own method, target and body, so each one goes through
# naos-api sign; the body is written to a file first so the signature covers the exact bytes.
acurl() {
    local args=() method="" url="" data=0 body line headers=()
    body="$(mktemp "$TEMP_DIR/acurl.XXXXXX")"
    while [ $# -gt 0 ]; do
        case "$1" in
        -X)
            method="$2"
            args+=(-X "$2")
            shift 2
            ;;
        -d | --data | --data-binary)
            data=1
            if [ "$2" = @- ]; then cat >"$body"; else printf '%s' "$2" >"$body"; fi
            shift 2
            ;;
        "$api"/*)
            url="$1"
            args+=("$1")
            shift
            ;;
        *)
            args+=("$1")
            shift
            ;;
        esac
    done
    if [ -z "$method" ]; then
        if [ "$data" = 1 ]; then method=POST; else method=GET; fi
    fi
    while IFS= read -r line; do headers+=(-H "$line"); done < <(
        "$VENV/bin/naos-api" sign "$method" "${url#"$api"}" --body "$body" \
            --api "$api" --user admin --password-file "$TEMP_DIR/operator"
    )
    [ "$data" = 0 ] || args+=(--data-binary @"$body")
    local status=0
    curl "${headers[@]}" -H "Content-Type: application/json" "${args[@]}" || status=$?
    rm -f -- "$body"
    return "$status"
}

# A second tmux window gets a shell next to the agent, and the lines are typed into it.
guest() {
    {
        sleep 2
        printf '\002c'
        sleep 3
        for line in "$@"; do
            printf '%s\r' "$line"
            sleep 1
        done
        sleep "${guest_wait:-25}"
    } | NAOS_AGENT_API_URL="$api" \
        NAOS_AGENT_NAME=alpha \
        NAOS_AGENT_STATE_DIR="$TEMP_DIR/state" \
        NAOS_AGENT_ENROLLMENT_TOKEN_FILE="$TEMP_DIR/enrollment" \
        NAOS_AGENT_VM_DIR="$TEMP_DIR/runs" \
        cargo run -q -p naos-runner --features smoke-stubs -- console "$run" >>"${console_log:-$TEMP_DIR/console.log}" 2>&1
}

# Every gate call the guest makes is one audit line of the runner, which took the decision.
mcp_calls() {
    grep '"event":"mcp_call"' "$TEMP_DIR/agent.log" |
        grep -c "\"server\":\"$1\",\"tool\":\"$2\",.*\"decision\":\"$3\"" || true
}

model_calls() {
    grep '"event":"model_call"' "$TEMP_DIR/agent.log" |
        grep -c "\"provider\":\"$1\",.*\"decision\":\"$2\".*\"category\":\"$3\"" || true
}

# Both dialects answer through the gateway, a foreign model and a spent budget do not, and no key
# the runner set ever reaches the guest, a log or the audit.
check_models() {
    grep -q 'MODEL-ENV http://127.0.0.1:4000/v1 http://127.0.0.1:4000 http://127.0.0.1:4000' "$TEMP_DIR/console.log" ||
        fail "the guest environment does not point at the model gateway"
    grep -q 'echo-<redacted>' "$TEMP_DIR/console.log" || fail "the echoed key was not redacted"
    for call in "alpha allow none" "beta allow none" "unknown deny denied" "alpha deny budget"; do
        # shellcheck disable=SC2086  # the three fields are one argument each
        [ "$(model_calls $call)" -ge 1 ] || fail "no model_call for: $call"
    done
    [ "$(model_calls beta deny feature)" -ge 2 ] ||
        fail "the gateway passed a provider feature or a url the provider would download"
    [ "$(events model_attached)" -ge 1 ] || fail "model_attached is missing from the agent log"
    for value in "$openai_key" "$anthropic_key"; do
        if grep -qF -- "$value" "$TEMP_DIR/console.log" "$TEMP_DIR/agent.log"; then
            fail "a provider key reached the guest or the runner log"
        fi
    done
}

# The file is searched as bytes, so pages the database freed count too.
check_sealed() {
    grep -qa 'v1\.s1\.' "$TEMP_DIR/naos.db" || fail "the database holds no encrypted secret"
    for value in "$openai_key" "$anthropic_key" "$secret_key"; do
        ! grep -qaF -- "$value" "$TEMP_DIR"/naos.db* || fail "a secret or its key is in the database"
    done
}

model_card() {
    curl -fsS "$web/runs/$run" >"$TEMP_DIR/run-model.html"
    for text in "$model_policy" "of 10 · 100%" "token budget spent" "model outside the policy" "openai-key"; do
        grep -qF -- "$text" "$TEMP_DIR/run-model.html" || return 1
    done
}

# The Run overview follows the budget from the audit and names each key by its secret only.
check_model_card() {
    wait_for 60 model_card
    for value in "$openai_key" "$anthropic_key" "$operator"; do
        ! grep -qF -- "$value" "$TEMP_DIR/run-model.html" || fail "the model card carries a credential"
    done
}

# The read model the operator screens render, rather than the raw row.
check_run_view() {
    acurl -fsS "$api/api/v1/runs/$run" | "$VENV/bin/python" -c '
import json, sys
status, finished = sys.argv[1], sys.argv[2] == "finished"
row = json.load(sys.stdin)
seen = {"seq": row["seq"], "status": row["status"], "workspace": row["workspace"]}
wanted = {"seq": 1, "status": status, "workspace": "alpha"}
if seen != wanted:
    sys.exit(f"the run reads {seen}, expected {wanted}")
if (row["runner"] or {}).get("name") != "alpha":
    sys.exit(f"the run names the runner {row["runner"]}, expected alpha")
if row["started_at"] is None:
    sys.exit("the run carries no started_at")
if (row["finished_at"] is not None) != finished:
    sys.exit(f"finished_at is {row["finished_at"]} while the run is {sys.argv[2]}")
' "$1" "$2"
}

check_merge_summary() {
    acurl -fsS "$api/api/v1/runs/$run" | "$VENV/bin/python" -c '
import json, sys
merge = json.load(sys.stdin)["merge"]
if not merge or merge["changed"] < 1:
    sys.exit(f"the waiting run summarises its merge as {merge}")
'
}

listed() {
    acurl -fsS "$api/api/v1/runs?state=$1" | "$VENV/bin/python" -c '
import json, sys
sys.exit(0 if sys.argv[1] in [row["id"] for row in json.load(sys.stdin)] else 1)
' "$run"
}

check_states() {
    listed "$1" || fail "the run is missing from state=$1"
    for state in active queued waiting_merge failed; do
        if [ "$state" != "$1" ] && listed "$state"; then
            fail "the run shows up under state=$state as well as state=$1"
        fi
    done
}

check_summary() {
    acurl -fsS "$api/api/v1/runs/summary" | "$VENV/bin/python" -c '
import json, sys
status, opened = sys.argv[1], int(sys.argv[2])
body = json.load(sys.stdin)
if body["counts"].get(status) != 1:
    sys.exit(f"the summary counts {body["counts"]}, expected one {status}")
if body["open"] != opened:
    sys.exit(f"the summary says {body["open"]} open, expected {opened}")
' "$1" "$2"
}

# capacity outlives a lease, so it is stored rather than counted per request.
check_runner_slots() {
    acurl -fsS "$api/api/v1/runners" | "$VENV/bin/python" -c '
import json, sys
(row,) = json.load(sys.stdin)
if row["capacity"] is None:
    sys.exit("the runner reports no capacity")
held = [held["seq"] for held in row["runs"]]
if held != [1]:
    sys.exit(f"the runner holds {held}, expected the smoke run")
if row["lease_acquired_at"] is None or row["lease_expires_at"] is None:
    sys.exit("the live runner names no lease window")
placement = row["placement"]
if not placement["version"] or not placement["platform"] or not placement["address"]:
    sys.exit(f"the runner reported no placement: {placement}")
if not row["heartbeat_seconds"]:
    sys.exit("the runner reported no heartbeat interval")
'
}

page() {
    curl -fsS "$web/runs${1:+?state=$1}"
}

# The page is read as an operator reads it: the run number, the state it is in and
# the runner it landed on, rendered rather than fetched.
check_page() {
    page | "$VENV/bin/python" -c '
import sys
body = sys.stdin.read()
wanted = ["<div>#1</div>", f">{sys.argv[1]}</span>", ">alpha</span>", ">1 live</span>"]
missing = [text for text in wanted if text not in body]
if missing:
    sys.exit(f"the runs page is missing {missing}")
if "Bearer" in body or "Authorization" in body:
    sys.exit("the runs page carries the operator credential")
' "$1"
}

# The fleet as the runners page shows it, then the runner popup with its placement and the run.
check_runners_page() {
    local runner
    runner="$(acurl -fsS "$api/api/v1/runners" | "$VENV/bin/python" -c '
import json, sys
print(json.load(sys.stdin)[0]["id"])
')"
    curl -fsS "$web/runners" | "$VENV/bin/python" -c '
import sys
body = sys.stdin.read()
wanted = [">alpha</span>", "dot dot--lg tone-green", "runners-table__load", "runners-table__rotates"]
missing = [text for text in wanted if text not in body]
if missing:
    sys.exit(f"the runners page is missing {missing}")
if "Bearer" in body or "token_hash" in body:
    sys.exit("the runners page carries a credential")
'
    for tab in "" /runs /audit; do
        curl -fsS "$web/runners/$runner$tab" | "$VENV/bin/python" -c '
import sys
body, tab = sys.stdin.read(), sys.argv[1]
wanted = {"": ["naos-runner v", "rotates in", "#1</span>"], "/runs": ["#1</div>"], "/audit": ["lease_acquired"]}[tab]
missing = [text for text in wanted if text not in body]
if missing:
    sys.exit(f"the runner popup {tab or "overview"} is missing {missing}")
if "Bearer" in body or "token_hash" in body:
    sys.exit("the runner popup carries a credential")
' "$tab"
    done
}

# Exactly one filter holds the run, and it is the one its state belongs to.
check_page_filters() {
    local found=""
    for state in active queued waiting_merge failed; do
        if page "$state" | grep -q "<div>#1</div>"; then found="$found $state"; fi
    done
    [ "$found" = " $1" ] || fail "the page lists the run under '\''$found'\'', expected $1"
}

check_gates() {
    grep -q NAOS-SMOKE-DONE "$TEMP_DIR/console.log" || fail "the guest commands did not finish"
    for tool in read_file list_dir grep http_request; do
        grep -q "TOOL-$tool\b" "$TEMP_DIR/console.log" ||
            fail "$tool is missing from the tools/list reply"
    done
    # The shell gate serves the host workspace, so it still reads the text the guest overwrote.
    grep -q '"text":"alpha' "$TEMP_DIR/console.log" ||
        fail "the shell gate did not read the host workspace"
    # naos-mcpd gives each request an id of its own, so the runner sees no reused one.
    grep -q '"id":11,"jsonrpc":"2.0","result":{}' "$TEMP_DIR/console.log" ||
        fail "a request with a reused id got no answer of its own"
    for call in "shell read_file allow" "network http_request allow" "shell read_file deny" \
        "shell git_status deny" "network http_request deny" "alpha search deny" "delta search deny" \
        "shell list_dir allow" "shell list_dir deny" "shell grep allow" "shell grep deny"; do
        # shellcheck disable=SC2086  # the three fields are one argument each
        [ "$(mcp_calls $call)" -ge 1 ] || fail "no mcp_call for: $call"
    done
    # One denied call per argument rule: a prefix, an equality, a regex. Read from the runner's audit,
    # since the console is a tmux screen that can drop a burst of replies; the guest still sees one.
    local rules=""
    for tool in list_dir grep read_file; do
        rules="$rules $(grep '"event":"mcp_call"' "$TEMP_DIR/agent.log" |
            grep "\"server\":\"shell\",\"tool\":\"$tool\",.*\"decision\":\"deny\"" |
            sed -n 's/.*"category":"denied","rule":"\([0-9]*\)".*/\1/p' | tail -1)"
    done
    # shellcheck disable=SC2086  # one rule number per word
    [ "$(printf '%s\n' $rules | sort -u | wc -l)" -eq 3 ] ||
        fail "the deny rules did not each refuse their call: rules$rules"
    grep -q 'denied by rule [0-9]' "$TEMP_DIR/console.log" ||
        fail "a refused call did not name its rule"
    # Counted in the runner log: the console is a terminal, and a burst of replies can lose a line.
    [ "$(grep '"event":"mcp_call"' "$TEMP_DIR/agent.log" |
        grep -c '"decision":"deny".*"category":"denied","rule":"none"')" -ge 4 ] ||
        fail "a call no rule allows was not refused"
    grep -q 'no rule allows this call' "$TEMP_DIR/console.log" ||
        fail "a refused call did not say that no rule allows it"
    # The granted secret reaches the guest and nothing else of naos; the server credential never does.
    grep -qF -- "$agent_secret" "$TEMP_DIR/console.log" || fail "the granted secret did not come back"
    grep -qF -- "$secret" "$TEMP_DIR/console.log" && fail "a server credential reached the guest"
    grep -q 'agent-key' "$TEMP_DIR/console.log" || fail "secrets__list did not name the granted secret"
    grep -qF -- "$agent_secret" "$TEMP_DIR/agent.log" && fail "a secret value reached the runner log"
    # The guest printed the value on its own console, so only that log may hold it.
    grep -rqF --exclude=console.log -- "$agent_secret" "$TEMP_DIR/state" "$TEMP_DIR/runs" &&
        fail "a secret value reached the runner's state"
    for read in '"name":"agent-key","decision":"allow"' '"name":"alpha-token","decision":"deny"'; do
        grep '"event":"secret_read"' "$TEMP_DIR/agent.log" | grep -qF -- "$read" ||
            fail "no secret_read for: $read"
    done
    # No rule denies alpha, so a refused search that names a rule is its spent budget.
    grep '"event":"mcp_call"' "$TEMP_DIR/agent.log" |
        grep -q '"server":"alpha","tool":"search",.*"decision":"deny".*"category":"denied","rule":"[0-9]' ||
        fail "a spent rule budget was not refused"
    grep '"event":"mcp_call"' "$TEMP_DIR/agent.log" | grep -q '"decision":"allow".*"rule":"[0-9]' ||
        fail "an allowed mcp_call does not name its rule"
    for event in shell_allowed shell_denied network_allowed network_denied; do
        [ "$(events "$event")" -ge 1 ] || fail "$event is missing from the agent log"
    done
}

# The runner holds a changed policy once it logs one more <kind>_policy_configured.
policy_applied() {
    [ "$(events "$1_policy_configured")" -gt "$configured" ]
}

change_policy() {
    configured="$(events "$1_policy_configured")"
    acurl -fsS "$api/api/v1/runs/$run/policies" -o /dev/null -d "$2"
    wait_for 60 policy_applied "$1"
}

# The edit dialog is posted as a browser posts it: every field it renders, checked boxes and
# picked options included, plus the extra fields given as name=value arguments.
mcp_dialog_fields() {
    curl -fsS "$web/runs/$run/mcp" | "$VENV/bin/python" -c '
import html.parser, sys, urllib.parse


class Form(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields, self.select, self.options = [], None, []

    def handle_starttag(self, tag, attrs):
        found = dict(attrs)
        if tag == "input" and found.get("name"):
            kind = found.get("type", "text")
            if kind in ("radio", "checkbox"):
                if "checked" in found:
                    self.fields.append((found["name"], found.get("value") or "on"))
            elif kind != "search":
                self.fields.append((found["name"], found.get("value") or ""))
        elif tag == "select":
            self.select, self.options = found["name"], []
        elif tag == "option" and self.select:
            self.options.append((found.get("value") or "", "selected" in found))

    def handle_endtag(self, tag):
        if tag == "select" and self.select:
            picked = [value for value, chosen in self.options if chosen] or [self.options[0][0]]
            self.fields.append((self.select, picked[0]))
            self.select = None


form = Form()
form.feed(sys.stdin.read())
extra = [tuple(arg.split("=", 1)) for arg in sys.argv[1:]]
print(urllib.parse.urlencode(form.fields + extra))
' "$@"
}

# The Run's mcp policy is changed through the web: the dialog, its confirm, then apply.
web_change_mcp() {
    local fields="$1" ask="$2"
    configured="$(events mcp_policy_configured)"
    curl -fsS "$web/runs/$run/mcp" --data "$fields&step=review" | grep -qF -- "$ask" ||
        fail "the mcp change confirm does not say: $ask"
    [ "$(curl -fsS -o /dev/null -w '%{redirect_url}' "$web/runs/$run/mcp/apply" --data "$fields")" = \
        "$web/runs/$run" ] || fail "the mcp change did not return to the run"
    wait_for 60 policy_applied mcp
}

# A server is registered through the MCP page; its popup and the Run's card name what the Run holds.
check_mcp_page() {
    [ "$(curl -fsS -o /dev/null -w '%{redirect_url}' "$web/mcp/_new" \
        --data-urlencode "name=epsilon" --data-urlencode "url=https://example.com/epsilon" \
        --data-urlencode "credential=" --data-urlencode "timeout=20" --data-urlencode "calls=30")" = \
        "$web/mcp/epsilon" ] || fail "registering a server through the web did not open it"
    acurl -fsS "$api/api/v1/mcp-servers/epsilon" | "$VENV/bin/python" -c '
import json, sys
row = json.load(sys.stdin)
if (row["url"], row["timeout_seconds"], row["max_calls_per_minute"]) != ("https://example.com/epsilon", 20, 30):
    sys.exit(f"the web registered another entry: {row}")
'
    curl -fsS "$web/mcp" >"$TEMP_DIR/mcp-list.html"
    curl -fsS "$web/mcp/delta" >"$TEMP_DIR/mcp-delta.html"
    curl -fsS "$web/mcp/alpha" >"$TEMP_DIR/mcp-alpha.html"
    curl -fsS "$web/mcp/epsilon/disable" >"$TEMP_DIR/mcp-disable.html"
    curl -fsS "$web/runs/$run" >"$TEMP_DIR/mcp-run.html"
    "$VENV/bin/python" - "$TEMP_DIR" "$run" "$secret" "$agent_secret" "$operator" <<'PY' || fail "the mcp screens are wrong"
import sys
temp, run, *secrets = sys.argv[1:]
wanted = {
    "list": ["MCP servers", "/mcp/epsilon", "https://example.com/delta", "alpha-token", "built-in"],
    "delta": [f"/runs/{run}", "current entry", "tools appear as delta__"],
    "alpha": ["Calls today", "LAST CALLS", "alpha-token"],
    "disable": ["Disable epsilon?", "Disable server"],
    "run": ["SERVERS HELD NOW", "delta", "temporary", "POLICY HISTORY", "Change MCP policy"],
}
for name, texts in wanted.items():
    body = open(f"{temp}/mcp-{name}.html").read()
    missing = [text for text in texts if text not in body]
    if missing:
        sys.exit(f"mcp {name} is missing {missing}")
    # The entry note names the Bearer header itself, so only the values are looked for.
    if any(value in body for value in secrets):
        sys.exit(f"mcp {name} carries a credential")
PY
}

# An agent is registered through the A2A page; it stays unpinned until its card is read and pinned.
check_a2a_page() {
    [ "$(curl -fsS -o /dev/null -w '%{redirect_url}' "$web/a2a/_new" \
        --data-urlencode "name=zeta" --data-urlencode "card_url=https://example.com/zeta" \
        --data-urlencode "credential=" --data-urlencode "auth=bearer" --data-urlencode "timeout=20" \
        --data-urlencode "calls=30" --data-urlencode "kib=16")" = "$web/a2a/zeta" ] ||
        fail "registering an a2a agent through the web did not open it"
    acurl -fsS "$api/api/v1/a2a-agents/zeta" | "$VENV/bin/python" -c '
import json, sys
row = json.load(sys.stdin)
got = (row["card_url"], row["timeout_seconds"], row["max_input_bytes"], row["card_digest"])
if got != ("https://example.com/zeta", 20, 16384, None):
    sys.exit(f"the web registered another agent: {row}")
'
    curl -fsS "$web/a2a" | grep -qF '>NOT PINNED<' || fail "the a2a page does not list zeta unpinned"
    curl -fsS "$web/a2a/zeta" | grep -qF 'not pinned</span>' || fail "the a2a panel is wrong"
    curl -fsS "$web/a2a/zeta/disable" | grep -qF 'Disable zeta?' || fail "the a2a disable ask is wrong"
}

# The server added to the started Run was routed to, and is unknown once it was taken away.
check_live_policy() {
    grep -q NAOS-SMOKE-DETACHED "$TEMP_DIR/console.log" || fail "the guest did not call the removed server"
    [ "$(mcp_calls unknown unknown deny)" -ge 1 ] ||
        fail "a server taken away from the run still answered"
    acurl -fsS "$api/api/v1/runs/$run" | "$VENV/bin/python" -c '
import json, sys

rows = json.load(sys.stdin)["policy_history"]
held = [(row["kind"], row["previous_id"], row["policy_id"]) for row in rows]
mcp, network, shell, model = sys.argv[1:]
kept = [("mcp", mcp, None), ("mcp", None, mcp)]
kept += [("network", network, None), ("shell", shell, None)]
kept += [("network", None, network), ("shell", None, shell)]
kept += [("model", model, None), ("model", None, model)]
if held != kept:
    sys.exit(f"the run did not keep the policies it held: {held}")
' "$mcp_policy" "$network_policy" "$shell_policy" "$model_policy"
    acurl -fsS "$api/api/v1/audit?event=policy_changed&run_id=$run" | "$VENV/bin/python" -c '
import json, sys

if len(json.load(sys.stdin)) != 8:
    sys.exit("the policy changes of the run are not audited")
'
}

# Every decision of the network gate about one host, counted in the runner log.
network_decisions() {
    grep "\"event\":\"network_$1\"" "$TEMP_DIR/agent.log" | grep -c "\"host\":\"$2\"" || true
}

# A host added to the started Run is reached, and denied again once it is taken away.
check_live_network() {
    [ "$(network_decisions allowed www.wikipedia.org)" -ge 1 ] ||
        fail "a host added to the run was not reached"
    [ "$(network_decisions denied www.wikipedia.org)" -gt "$refused" ] ||
        fail "a host taken away from the run still answered"
}

# One model's calls by decision and category, counted in the runner log.
model_answers() {
    grep '"event":"model_call"' "$TEMP_DIR/agent.log" | grep "\"model\":\"$1\"" |
        grep "\"decision\":\"$2\"" | grep -c "\"category\":\"$3\"" || true
}

# A model added to the started Run answers, a removed one is refused, and the stored policy given
# back finds the token budget the Run already spent.
check_live_models() {
    grep -q NAOS-SMOKE-MODELS-BACK "$TEMP_DIR/console.log" || fail "the guest did not call the models again"
    [ "$(model_answers alpha-large allow none)" -ge 1 ] || fail "a model added to the run did not answer"
    [ "$(model_answers beta-large deny denied)" -ge 1 ] ||
        fail "a model taken away from the run still answered"
    [ "$(model_answers beta-large deny budget)" -ge 1 ] ||
        fail "the stored model policy given back did not keep the spent budget"
}

# The Gates tab lists the host the Run was denied, with the reason the gate gave.
check_gates_tab() {
    curl -fsS "$web/runs/$run/gates?decision=denied" >"$TEMP_DIR/run-gates.html"
    for text in "NETWORK POLICY" "www.wikipedia.org" "no matching allow rule" "Denied ·"; do
        grep -qF -- "$text" "$TEMP_DIR/run-gates.html" || fail "the gates tab misses: $text"
    done
}

# A capability taken away from the started Run is denied, and answers again once it is given back.
check_live_shell() {
    grep -q NAOS-SMOKE-REGRANTED "$TEMP_DIR/console.log" || fail "the guest did not call the gate again"
    grep '"event":"shell_denied"' "$TEMP_DIR/agent.log" | grep '"capability":"list_dir"' |
        grep -q 'capability not granted' || fail "a capability taken away from the run still answered"
    [ "$(mcp_calls shell list_dir allow)" -gt "$listed" ] ||
        fail "a capability given back to the run did not answer"
}

# The shell view lists the capability the Run was denied, with the reason the gate gave.
check_shell_tab() {
    curl -fsS "$web/runs/$run/gates/shell?decision=denied" >"$TEMP_DIR/run-shell.html"
    for text in "SHELL POLICY" "CALLS BY CAPABILITY" "list_dir" "capability not granted" "Denied ·"; do
        grep -qF -- "$text" "$TEMP_DIR/run-shell.html" || fail "the shell view misses: $text"
    done
}

model_tab() {
    curl -fsS "$web/runs/$run/gates/model?decision=denied" >"$TEMP_DIR/run-model-tab.html"
    for text in "MODEL POLICY" "SPENT OVER THE RUN" "CALLS BY MODEL" "$model_policy" "openai-key" \
        "token budget spent" "model outside the policy" "Denied ·"; do
        grep -qF -- "$text" "$TEMP_DIR/run-model-tab.html" || return 1
    done
}

# The model view lists every call of the Run with its tokens and why the refused ones were refused.
check_model_tab() {
    wait_for 60 model_tab
    for value in "$openai_key" "$anthropic_key" "$operator"; do
        ! grep -qF -- "$value" "$TEMP_DIR/run-model-tab.html" || fail "the model view carries a credential"
    done
}

mcp_tab() {
    curl -fsS "$web/runs/$run/gates/mcp?decision=denied" >"$TEMP_DIR/run-mcp-tab.html"
    for text in "MCP POLICY" "MCP OVER THE RUN" "GATE EVENTS" "CALLS BY SERVER AND TOOL" \
        "mcp_policy_configured" "no rule allows this call" "denied by rule" "Denied ·"; do
        grep -qF -- "$text" "$TEMP_DIR/run-mcp-tab.html" || return 1
    done
}

# The MCP view lists the calls the Run was denied and the rule that denied each, and names secrets only.
check_mcp_tab() {
    wait_for 60 mcp_tab
    curl -fsS "$web/runs/$run/gates/mcp?decision=secrets" >"$TEMP_DIR/run-mcp-secrets.html"
    for text in "SECRETS THE AGENT ASKED FOR" "agent-key" "alpha-token" "not granted" \
        "A value read belongs to the agent" "CALLS TO SECRETS"; do
        grep -qF -- "$text" "$TEMP_DIR/run-mcp-secrets.html" || fail "the secrets view lacks: $text"
    done
    for value in "$agent_secret" "$secret" "$operator"; do
        ! grep -qF -- "$value" "$TEMP_DIR/run-mcp-tab.html" "$TEMP_DIR/run-mcp-secrets.html" ||
            fail "the mcp view carries a secret"
    done
}

# The Run's grant requests as the API holds them: seq, status and code, one per line.
grant_rows() {
    acurl -fsS "$api/api/v1/runs/$run/grants" | "$VENV/bin/python" -c '
import json, sys
for row in json.load(sys.stdin):
    print(row["seq"], row["status"], row["code"] or "-", row["id"])
'
}

grants_filed() {
    [ "$(grant_rows | wc -l)" -ge "$1" ]
}

grant_is() {
    grant_rows | grep -q "^$1 $2 "
}

grant_id() {
    grant_rows | awk -v seq="$1" '$1 == seq {print $4}'
}

# A grant answered changes the desired state, so each gate it touches logs one more configuration.
grants_applied() {
    local kind
    for kind in "$@"; do
        [ "$(events "${kind}_policy_configured")" -gt "${applied[$kind]}" ] || return 1
    done
}

mark_applied() {
    declare -gA applied
    local kind
    for kind in network shell mcp; do applied[$kind]="$(events "${kind}_policy_configured")"; done
}

grant_request() {
    printf '{"jsonrpc":"2.0","id":%s,"method":"tools/call","params":{"name":"grants__request","arguments":%s}}' "$1" "$2"
}

# The agent asks for a host, a capability and a server; the fourth request is past the limit.
ask_for_grants() {
    guest \
        "cat > /tmp/rpc <<'JSON'" \
        "$(grant_request 40 '{"kind":"network","protocol":"https","host":"www.wikipedia.org","reason":"the smoke reads the wiki"}')" \
        "$(grant_request 41 '{"kind":"shell","capability":"git_status","reason":"the smoke reads git"}')" \
        "$(grant_request 42 '{"kind":"mcp","server":"delta","reason":"the smoke searches delta"}')" \
        "$(grant_request 43 '{"kind":"network","host":"www.example.org","reason":"one too many"}')" \
        '{"jsonrpc":"2.0","id":44,"method":"tools/call","params":{"name":"grants__list","arguments":{}}}' \
        "JSON" \
        "{ cat /tmp/rpc; sleep 5; } | naos-mcp" \
        "echo NAOS-SMOKE-ASKED"
    grep -q NAOS-SMOKE-ASKED "$TEMP_DIR/console.log" || fail "the guest did not ask for grants"
    wait_for 60 grants_filed 4
    for want in "1 pending" "2 pending" "3 pending" "4 refused grant_limit"; do
        grant_rows | grep -q "^$want " || fail "the grant requests were not filed as: $want"
    done
    curl -fsS "$web/runs" | grep -qF "3 grants" || fail "the runs list does not count the waiting grants"
    curl -fsS "$web/runs/$run/grants" >"$TEMP_DIR/run-grants.html"
    for text in "WAITING FOR YOUR ANSWER · 3" "AGENT'S WORDS" "the smoke reads the wiki" \
        "https://www.wikipedia.org" "delta · every tool" "git_status" "Allow for 60 min" "grant_limit"; do
        grep -qF -- "$text" "$TEMP_DIR/run-grants.html" || fail "the grants tab misses: $text"
    done
}

# Once by the API, a window set and a timed grant by the web, a whole server for the Run by the web.
answer_grants() {
    local seq mode
    mark_applied
    acurl -fsS -o /dev/null "$api/api/v1/runs/$run/grants/$(grant_id 1)/allow" -d '{"mode": "once"}'
    [ "$(curl -fsS -o /dev/null -w '%{redirect_url}' "$web/grant-settings" --data "window_minutes=5")" = \
        "$web/policies" ] || fail "the grant window was not set through the web"
    curl -fsS "$web/policies" | grep -qF "changed by admin" || fail "the policies page does not show the window"
    [ "$(acurl -fsS "$api/api/v1/grant-settings" | field window_minutes)" = 5 ] ||
        fail "the web did not set the grant window"
    for pick in "2 timed" "3 run"; do
        read -r seq mode <<<"$pick"
        [ "$(curl -fsS -o /dev/null -w '%{redirect_url}' "$web/runs/$run/grants/$(grant_id "$seq")/allow" \
            --data "mode=$mode")" = "$web/runs/$run/grants" ] || fail "the web did not allow grant $seq"
    done
    wait_for 60 grants_applied network shell mcp
    grant_is 2 allowed || fail "the timed grant is not allowed"
    curl -fsS "$web/runs/$run/grants" >"$TEMP_DIR/run-grants.html"
    for text in "ACTIVE · 3" "for this Run" "left · until" "once · not used yet" "Revoke"; do
        grep -qF -- "$text" "$TEMP_DIR/run-grants.html" || fail "the grants tab misses: $text"
    done
}

# A git_status the gate let through fails in the workspace, which is no repository; one it refused
# says the capability is not granted.
git_passed() {
    grep '"event":"shell_denied"' "$TEMP_DIR/agent.log" | grep '"capability":"git_status"' |
        grep -vc 'capability not granted' || true
}

# A call the broker routed to delta names the rule that allowed it, whatever delta answered.
delta_routed() {
    grep '"event":"mcp_call"' "$TEMP_DIR/agent.log" |
        grep -c '"server":"delta","tool":"search",.*"rule":"[0-9]' || true
}

# The host opens for one call only, the capability and the server answer for their grants.
use_grants() {
    local reached refused gits routed
    reached="$(network_decisions allowed www.wikipedia.org)"
    refused="$(network_decisions denied www.wikipedia.org)"
    gits="$(git_passed)"
    routed="$(delta_routed)"
    guest \
        "cat > /tmp/rpc <<'JSON'" \
        '{"jsonrpc":"2.0","id":50,"method":"tools/call","params":{"name":"http_request","arguments":{"method":"GET","url":"https://www.wikipedia.org/"}}}' \
        '{"jsonrpc":"2.0","id":51,"method":"tools/call","params":{"name":"http_request","arguments":{"method":"GET","url":"https://www.wikipedia.org/"}}}' \
        '{"jsonrpc":"2.0","id":52,"method":"tools/call","params":{"name":"git_status","arguments":{"path":"/naos/alpha"}}}' \
        '{"jsonrpc":"2.0","id":53,"method":"tools/call","params":{"name":"delta__search","arguments":{}}}' \
        "JSON" \
        "{ cat /tmp/rpc; sleep 5; } | naos-mcp" \
        "echo NAOS-SMOKE-GRANTED"
    grep -q NAOS-SMOKE-GRANTED "$TEMP_DIR/console.log" || fail "the guest did not use its grants"
    [ "$(network_decisions allowed www.wikipedia.org)" -eq $((reached + 1)) ] ||
        fail "a host allowed once did not answer exactly once"
    [ "$(network_decisions denied www.wikipedia.org)" -gt "$refused" ] ||
        fail "a host allowed once answered a second call"
    [ "$(git_passed)" -gt "$gits" ] || fail "a capability granted for a time was not let through"
    [ "$(delta_routed)" -gt "$routed" ] || fail "a server granted for the run was not routed to"
    wait_for 60 grant_is 1 used
}

# naos-cli denies a new request and revokes the server, which the agent then loses.
cli_grants() {
    local unknown event
    cargo build -q -p naos-cli
    cli login --api "$api" --user admin --password-stdin <"$TEMP_DIR/operator" >/dev/null
    guest \
        "cat > /tmp/rpc <<'JSON'" \
        "$(grant_request 45 '{"kind":"network","host":"www.example.org","reason":"asked again"}')" \
        "JSON" \
        "{ cat /tmp/rpc; sleep 5; } | naos-mcp" \
        "echo NAOS-SMOKE-ASKED-AGAIN"
    wait_for 60 grants_filed 5
    cli grants "$run" | grep -q '^5 *network *https://www.example.org *pending' ||
        fail "naos-cli does not list the waiting request"
    cli deny "$run" 5 | grep -q 'is denied' || fail "naos-cli did not deny the request"
    grant_is 5 denied || fail "the request denied by naos-cli is not denied"
    mark_applied
    cli revoke "$run" 3 | grep -q 'is revoked' || fail "naos-cli did not revoke the server"
    wait_for 60 grants_applied mcp
    unknown="$(mcp_calls unknown unknown deny)"
    guest \
        "cat > /tmp/rpc <<'JSON'" \
        '{"jsonrpc":"2.0","id":54,"method":"tools/call","params":{"name":"delta__search","arguments":{}}}' \
        "JSON" \
        "{ cat /tmp/rpc; sleep 5; } | naos-mcp" \
        "echo NAOS-SMOKE-REVOKED"
    grep -q NAOS-SMOKE-REVOKED "$TEMP_DIR/console.log" || fail "the guest did not call the revoked server"
    [ "$(mcp_calls unknown unknown deny)" -gt "$unknown" ] || fail "a revoked server still answered"
    for event in grant_requested grant_refused grant_allowed grant_used grant_denied grant_revoked \
        grant_settings_changed; do
        acurl -fsS "$api/api/v1/audit?event=$event" | grep -q "\"event\":\"$event\"" ||
            fail "$event is missing from the audit"
    done
}

check_diff() {
    local diff
    diff="$(echo "$TEMP_DIR"/runs/*/diff.json)"
    [ "$(stat -c %a "$diff")" = 600 ] || fail "$diff is not 0600"
    [ -e "$(dirname "$diff")/upper.img" ] || fail "the upper disk is gone after collection"
    "$VENV/bin/python" - "$diff" <<'PY' || fail "the workspace diff is wrong"
import json
import sys

entries = json.load(open(sys.argv[1]))["entries"]
found = {(entry["path"], entry["change"], entry.get("from")) for entry in entries}
expected = {
    ("added.txt", "created", None),
    ("notes.txt", "modified", None),
    ("old.txt", "deleted", None),
    ("renamed.txt", "renamed", "moved.txt"),
    ("link", "rejected", None),
    ("rel", "created", None),
    ("pipe", "rejected", None),
    ("dir/gone.txt", "deleted", None),
    ("dir/keep.txt", "deleted", None),
    ("dir/new.txt", "created", None),
}
missing = sorted(expected - found)
probes = sorted(path for path, _, _ in found if path.startswith(".naos-probe"))
if missing or probes:
    sys.exit(f"missing {missing}, probe leftovers {probes}, in {entries}")
PY
}

# The Changes tab of the waiting run: every collected entry, told apart, and no credential.
check_changes_tab() {
    curl -fsS "$web/runs/$run/changes" | "$VENV/bin/python" -c '
import sys
body = sys.stdin.read()
wanted = [
    "run__tab run__tab--active", "Waiting for your decision", "renamed.txt", "moved.txt",
    ">created</span>", ">modified</span>", ">deleted</span>", ">renamed</span>", ">rejected</span>",
    "SELECTED ENTRY", "REJECTED",
]
missing = [text for text in wanted if text not in body]
if missing:
    sys.exit(f"the changes tab is missing {missing}")
if "Bearer" in body or "Authorization" in body:
    sys.exit("the changes tab carries the operator credential")
'
}

# The Changes tab after a decision: the conflict waiting for its resolution, then the report.
check_merge_tab() {
    curl -fsS "$web/runs/$run/changes" | "$VENV/bin/python" -c '
import sys
body = sys.stdin.read()
wanted = {
    "conflicts": ["1 conflict · nothing was written", "CONFLICT · 1 OF 1", "Send decision again"],
    "merged": ["Changes · merged", "REPORT", "WHERE THINGS WENT", "Decided by admin"],
}[sys.argv[1]]
missing = [text for text in wanted if text not in body]
if missing:
    sys.exit(f"the changes tab is missing {missing}")
' "$1"
}

check_merge() {
    local workspace="$TEMP_DIR/workspaces/alpha" kept
    kept="$(echo "$TEMP_DIR"/runs/archive/*/merge)"
    [ -e "$(dirname "$kept")/upper.img" ] || fail "the archive lost the upper disk"
    [ "$(cat "$workspace/notes.txt")" = beta ] || fail "notes.txt did not take the agent's version"
    [ "$(cat "$workspace/added.txt")" = gamma ] || fail "added.txt was not merged"
    [ "$(cat "$workspace/renamed.txt")" = "moved content" ] || fail "renamed.txt was not merged"
    [ "$(cat "$workspace/dir/new.txt")" = new ] || fail "dir/new.txt was not merged"
    [ "$(readlink "$workspace/rel")" = notes.txt ] || fail "the relative symlink was not merged"
    for gone in old.txt moved.txt dir/keep.txt dir/gone.txt link pipe; do
        if [ -e "$workspace/$gone" ] || [ -L "$workspace/$gone" ]; then
            fail "$gone should not be in the workspace"
        fi
    done
    [ "$(cat "$kept/backup/notes.txt")" = local ] || fail "the host edit of notes.txt was not kept"
    [ "$(cat "$kept/backup/old.txt")" = old ] || fail "the deleted old.txt was not kept"
    [ "$(cat "$kept/backup/dir/keep.txt")" = keep ] || fail "the deleted dir/keep.txt was not kept"
    if compgen -G "$workspace/.naos-merge-*" >/dev/null; then
        fail "the merge left its staging directory in the workspace"
    fi
}

# The Changes tab reads a merged path on both sides through the web, and the read is audited.
check_content() {
    local index
    index="$(merge_state | "$VENV/bin/python" -c '
import json, sys
entries = json.load(sys.stdin)["entries"]
print(next(at for at, entry in enumerate(entries) if entry["path"] == "notes.txt"))
')"
    curl -fsS "$web/runs/$run/changes?entry=$index" |
        grep -qF "data-stream=\"/runs/$run/changes/$index/content/ws\"" ||
        fail "the changes tab has no content pane for notes.txt"
    "$VENV/bin/python" - "$web" "$run" "$index" <<'CONTENT' || fail "the web did not read notes.txt"
import json
import os
import sys

import anyio
import httpx
from httpx_ws import aconnect_ws

SIDES = ("host", "agent")
SESSION = {"naos_session": os.environ["NAOS_WEB_SESSION"]}



async def read(ws: object, side: str) -> bytes:
    await ws.send_text(json.dumps({"side": side, "offset": 0, "length": 65536}))
    frame = getattr(await ws.receive(timeout=20), "data", None)
    if isinstance(frame, str):
        raise LookupError(f"{side}: {frame}")
    if frame[0] != SIDES.index(side) or int.from_bytes(frame[9:17], "big") != len(frame) - 17:
        sys.exit(f"the {side} side came back as {frame!r}")
    return frame[17:]


async def main() -> None:
    web, run, index = sys.argv[1:4]
    url = f"{web}/runs/{run}/changes/{index}/content/ws"
    # the runner dials its content socket on its own schedule
    for _ in range(20):
        try:
            async with httpx.AsyncClient(cookies=SESSION) as client, aconnect_ws(url, client) as ws:
                read_sides = {side: await read(ws, side) for side in SIDES}
            break
        except LookupError as err:
            print(err, file=sys.stderr)
            await anyio.sleep(1)
    else:
        sys.exit("the runner never answered for notes.txt")
    if read_sides != {"host": b"beta\n", "agent": b"beta\n"}:
        sys.exit(f"notes.txt read as {read_sides}")


anyio.run(main)
CONTENT
    acurl -fsS "$api/api/v1/runs/$run/events?limit=10000" | "$VENV/bin/python" -c '
import json, sys
rows = [row for row in json.load(sys.stdin) if row["event"] == "merge_content_viewed"]
if not rows or {(row["actor"], row["data"]["path"]) for row in rows} != {("operator", "notes.txt")}:
    sys.exit(f"the content read left no operator audit entry: {rows}")
'
}

# The runner posts its events after each cycle, so the timeline fills in shortly after the log.
audited() {
    acurl -fsS "$api/api/v1/runs/$run/events?limit=10000" |
        "$VENV/bin/python" -c '
import json, sys
rows = json.load(sys.stdin)
seen = {row["event"] for row in rows}
seen |= {("to", row["data"]["to"]) for row in rows if row["event"] == "run_transition"}
seen |= {("mcp_call", row["data"]["decision"]) for row in rows if row["event"] == "mcp_call"}
seen |= {("model_call", row["data"]["decision"]) for row in rows if row["event"] == "model_call"}
statuses = ("STARTING", "STARTED", "STOPPING", "COLLECTING", "WAITING_MERGE", "COMPLETED")
expected = {
    "run_created", "run_assigned", "vm_created", "workspace_shared", "network_allowed", "network_denied",
    "shell_allowed", "shell_denied", ("mcp_call", "allow"), ("mcp_call", "deny"),
    ("model_call", "allow"), ("model_call", "deny"),
    "workspace_collected", "diff_reported", "merge_decided", "merge_conflict", "merge_applied",
    "changes_archived", *(("to", status) for status in statuses),
}
sys.exit(0 if expected <= seen else f"not in the timeline yet: {sorted(map(str, expected - seen))}")
'
}

check_secrets() {
    local after=0 count page spool="$TEMP_DIR/state/audit.jsonl"
    : >"$TEMP_DIR/audit.json"
    # Every signed call logs in and adds a row, so a short page is the end, not an empty one.
    while page="$(acurl -fsS "$api/api/v1/audit?limit=1000&after=$after")"; do
        printf '%s\n' "$page" >>"$TEMP_DIR/audit.json"
        read -r count after < <(printf '%s' "$page" |
            "$VENV/bin/python" -c 'import json, sys; p = json.load(sys.stdin); print(len(p), p[-1]["seq"] if p else 0)')
        [ "$count" -ge 1000 ] || break
    done
    [ "$(stat -c %a "$spool")" = 600 ] || fail "$spool is not 0600"
    for value in "$operator" "$(cat "$TEMP_DIR/enrollment")" "$secret" "$agent_secret" "$openai_key" \
        "$anthropic_key" \
        "$(field token <"$TEMP_DIR/state/credentials.json")"; do
        if grep -qF -- "$value" "$TEMP_DIR/audit.json" "$spool"; then
            fail "a credential reached the audit trail"
        fi
    done
}

# The audit page counts the gate denials; a denial's popup names its policy and run timeline.
check_audit_page() {
    local denied
    denied="$(acurl -fsS "$api/api/v1/audit?event=network_denied&run_id=$run" |
        "$VENV/bin/python" -c '
import json, sys
row = json.load(sys.stdin)[0]
if row["received_at"] < row["at"]:
    sys.exit("a runner event reached the api before it was written")
print(row["id"])
')"
    acurl -fsS "$api/api/v1/audit/summary" | "$VENV/bin/python" -c '
import json, sys
summary = json.load(sys.stdin)
if min(summary["denials"].values()) < 1 or summary["spool_lag"] is None:
    sys.exit(f"the audit summary misses the smoke run: {summary}")
'
    for path in "/audit?q=network_denied" "/audit/$denied" "/audit/$denied/logs"; do
        curl -fsS "$web$path" >"$TEMP_DIR/audit.html"
        "$VENV/bin/python" - "$TEMP_DIR/audit.html" "$path" "$secret" "$operator" <<'PY' || fail "the audit page is wrong"
import re
import sys
page, path, *secrets = sys.argv[1:]
body = re.sub(r">\s+|\s+<", lambda m: m.group().strip(), open(page).read())
if path.endswith("/logs"):
    wanted = ["network_denied", "timeline of run #"]
elif "?" in path:
    wanted = ["network_denied", "tile__number"]
else:
    wanted = ["network_denied", "<dt>Gate</dt>", "<dd>network</dd>", 'hx-get="/runs/', 'hx-get="/runners/']
missing = [text for text in wanted if text not in body]
if missing:
    sys.exit(f"{path} is missing {missing}")
if any(value in body for value in secrets) or "Bearer" in body:
    sys.exit(f"{path} carries a credential")
PY
    done
}

# The Logs & Audit tab renders every event the run carries, refuses none, and exports them all.
check_run_logs() {
    acurl -fsS "$api/api/v1/runs/$run/events?limit=10000" >"$TEMP_DIR/events.json"
    curl -fsS "$web/runs/$run/logs" >"$TEMP_DIR/logs.html"
    curl -fsS "$web/runs/$run/logs?kind=errors" >"$TEMP_DIR/errors.html"
    curl -fsS "$web/runs/$run/logs/export" >"$TEMP_DIR/export.json"
    "$VENV/bin/python" - "$TEMP_DIR" "$secret" "$operator" <<'PY' || fail "the logs tab is wrong"
import json, re, sys
from pathlib import Path

temp, secrets = Path(sys.argv[1]), sys.argv[2:]
logs = (temp / "logs.html").read_text()
errors = (temp / "errors.html").read_text()
exported = json.loads((temp / "export.json").read_text())
timeline = json.loads((temp / "events.json").read_text())

def events(body):
    table = body[body.index("<tbody>") : body.index("</tbody>")]
    return re.findall(r'class="logs__event">([^<]*)<', table)

# The runner may post one more event between the reads, so the timeline is a prefix.
if exported[: len(timeline)] != timeline:
    sys.exit("the export is not the timeline of the run")
shown = len(events(logs))
if shown < len(timeline) or f"{shown} entries" not in logs:
    sys.exit("the tab does not show every event of the run")
if "refused:" in logs:
    sys.exit("the tab refused an event the api wrote")
wanted = {"run_created", "run_assigned", "run_transition", "network_denied", "merge_conflict"}
if missing := wanted - set(events(logs)):
    sys.exit(f"the tab is missing {sorted(missing)}")
if "network_denied" not in events(errors) or "run_created" in events(errors):
    sys.exit("the errors filter does not keep only the errors")
for value in secrets:
    if value in logs or value in errors:
        sys.exit("the logs tab carries a credential")
PY
}

# The overlay opened as a plain page: the run, its bound secret counted and never shown.
check_run_detail() {
    curl -fsS "$web/runs/$run" | "$VENV/bin/python" -c '
import sys
body = sys.stdin.read()
wanted = ["Run #1</h2>", f">{sys.argv[1]}</span>", "1 bound", "Lease fencing", "Stop run</a>"]
missing = [text for text in wanted if text not in body]
if missing:
    sys.exit(f"the run overlay is missing {missing}")
for value in sys.argv[2:]:
    if value in body:
        sys.exit("the run overlay carries a credential")
' "$1" "$secret" "$operator" "Bearer"
}

# Both actions ask in a popup of their own before anything is posted.
check_confirms() {
    curl -fsS "$web/runs/$run/stop" | grep -qF "Are you sure you want to stop $run?" ||
        fail "the stop confirm does not ask"
    curl -fsS "$web/runs/$run/rerun" | grep -qF "A new run will be created with these options:" ||
        fail "the rerun confirm does not list what the new run gets"
}

# Stop and rerun go through the web as a browser without htmx posts them.
web_post() {
    local data=()
    [ -z "${3:-}" ] || data=(--data-urlencode "key=$3")
    curl -fsS -o /dev/null -w '%{redirect_url}' -X POST "$web/runs/$1/$2" "${data[@]}"
}

# The dialog is driven as a browser without htmx drives it: open it, take its key,
# post the last step. The same form posted twice must land on one Run.
new_run() {
    [ -n "${dialog_key:-}" ] ||
        dialog_key="$(curl -fsS "$web/runs/new" | sed -n 's/.*name="key" value="\([0-9a-f]*\)".*/\1/p')"
    [ -n "$dialog_key" ] || fail "the new run dialog carries no key"
    local location
    location="$(curl -fsS -o /dev/null -w '%{redirect_url}' "$web/runs/new" \
        --data-urlencode "key=$dialog_key" \
        --data-urlencode "profile=$smoke_profile" \
        --data-urlencode "mode=update" \
        --data-urlencode "name=smoke" \
        --data-urlencode "cpu=2" \
        --data-urlencode "memory_mib=2048" \
        --data-urlencode "disk_gib=8" \
        --data-urlencode "timeout=3600" \
        --data-urlencode "merge=ask" \
        --data-urlencode "mounts=$mount_policy" \
        --data-urlencode "network=$network_policy" \
        --data-urlencode "shell=$shell_policy" \
        --data-urlencode "mcp=$mcp_policy" \
        --data-urlencode "model=$model_policy" \
        --data-urlencode "image=auto" \
        --data-urlencode "runner=auto")"
    [ "$location" = "$web/runs" ] || fail "the new run dialog did not create the run"
}

only_run() {
    "$VENV/bin/python" -c '
import json, sys
runs = json.load(sys.stdin)
if len(runs) != 1 or runs[0]["status"] != "PENDING":
    sys.exit(f"the dialog should have created one PENDING run, got {runs}")
spec = runs[0]["spec"]
if spec["runtime"] != {"cpu": 2, "memory_mib": 2048, "disk_gib": 8} or spec["runner"] is not None:
    sys.exit(f"the run does not carry the spec of the dialog: {spec}")
if spec["model"]["policy"] != sys.argv[1]:
    sys.exit(f"the run does not carry the model policy picked in the dialog: {spec}")
print(runs[0]["id"])
' "$1"
}

only_profile() {
    "$VENV/bin/python" -c '
import json, sys
profiles = json.load(sys.stdin)
if len(profiles) != 1 or profiles[0]["active_runs"] != 1:
    sys.exit(f"the dialog should have saved one profile with its run, got {profiles}")
print(profiles[0]["id"])
'
}

# The api, not only the form, refuses to change a profile while its run is active.
check_profile_locked() {
    local code
    code="$(acurl -sS -o /dev/null -w '%{http_code}' -X PUT \
        "$api/api/v1/profiles/$profile" \
        -d '{"spec": {"runtime": {"cpu": 4, "memory_mib": 2048, "disk_gib": 8}, "timeout": 3600}}')"
    [ "$code" = 409 ] || fail "a profile with an active run was updated ($code)"
}

# A policy is found by its digest, reads who uses it, and an equivalent document keeps its id.
check_policies_page() {
    local digest
    digest="$(acurl -fsS "$api/api/v1/policies/$network_policy" |
        "$VENV/bin/python" -c '
import json, sys
row = json.load(sys.stdin)
if sys.argv[1] not in row["profiles"] or row["runs_open"] < 1:
    sys.exit(f"the network policy misses its profile or run: {row}")
print(row["digest"])
' "$profile")"
    acurl -fsS "$api/api/v1/runs?policy=$network_policy" | "$VENV/bin/python" -c '
import json, sys
if [row["id"] for row in json.load(sys.stdin)] != [sys.argv[1]]:
    sys.exit("the runs of the network policy are wrong")
' "$run"
    curl -fsS "$web/policies?q=${digest:0:12}" >"$TEMP_DIR/policies-list.html"
    curl -fsS "$web/policies/$network_policy" >"$TEMP_DIR/policies-document.html"
    curl -fsS "$web/policies/$network_policy/used" >"$TEMP_DIR/policies-used.html"
    curl -fsS "$web/policies/$mcp_policy" >"$TEMP_DIR/policies-mcp.html"
    curl -fsS "$web/policies?kind=model" >"$TEMP_DIR/policies-kind.html"
    curl -fsS "$web/policies/$model_policy" >"$TEMP_DIR/policies-model.html"
    curl -fsS -X POST "$web/policies/new" --data-urlencode "kind=shell" \
        --data-urlencode "name=shell_alpha" --data-urlencode "cap.read_file=on" --data-urlencode "cap.list_dir=on" \
        --data-urlencode "cap.grep=on" >"$TEMP_DIR/policies-exists.html"
    "$VENV/bin/python" - "$TEMP_DIR" "$network_policy" "$shell_policy" "$run" "$model_policy" \
        "$secret" "$operator" "$openai_key" "$anthropic_key" <<'PY' || fail "the policies page is wrong"
import re
import sys
temp, network, shell, run, model, *secrets = sys.argv[1:]
wanted = {
    "list": [network, "tile__number"],
    "kind": [model, "2 providers"],
    "model": ["PROVIDERS · 2", "BUDGET · PER RUN", "SECRETS · 2", "anthropic-key"],
    "document": ["CANONICAL DOCUMENT", "www.google.com", "New from this"],
    "used": [run, "Open profile"],
    "mcp": ["SERVERS · 5", "SECRETS GRANTED TO AGENTS · 1", "agent-key", "secrets__list"],
    "exists": ["Policy already exists", shell],
}
for name, texts in wanted.items():
    body = open(f"{temp}/policies-{name}.html").read()
    missing = [text for text in texts if text not in body]
    if missing:
        notice = re.search(r'class="notice">([^<]*)', body)
        sys.exit(f"policies {name} is missing {missing}: {notice[1] if notice else body[:200]}")
    if any(value in body for value in secrets) or "Bearer" in body:
        sys.exit(f"policies {name} carries a credential")
PY
}

# The web posts a value and answers with a redirect that names the secret only.
secret_post() {
    printf '%s' "$2" | curl -fsS -o /dev/null -w '%{redirect_url}' -X POST "$web/secrets/$1" \
        --data-urlencode "value@-" "${@:3}"
}

# Posts the mount dialog of a secret, and prints where the web goes next.
mount_post() {
    curl -fsS -o "${3:-/dev/null}" -w '%{redirect_url}' -X POST "$web/secrets/beta-token/mount" \
        --data-urlencode "mount=$1" --data-urlencode "path=$2"
}

mount_is() {
    acurl -fsS "$api/api/v1/secrets/beta-token" |
        "$VENV/bin/python" -c 'import json, sys; sys.exit(json.load(sys.stdin)["mount"] != (sys.argv[1] or None))' "$1"
}

# A secret is created, rotated, mounted and deleted through the web; one in use is refused, none
# is shown, and a path the api refuses is explained and changes nothing.
check_secrets_page() {
    local first second
    first="$(token)"
    second="$(token)"
    [ "$(secret_post _new "$first" --data-urlencode "name=beta-token" --data-urlencode "term=1h" \
        --data-urlencode "mount=yes" --data-urlencode "path=/run/secrets/beta")" = \
        "$web/secrets/beta-token" ] || fail "the web did not create the secret"
    mount_is /run/secrets/beta || fail "the web did not create the secret with its path"
    [ "$(secret_post beta-token/rotate "$second")" = "$web/secrets/beta-token" ] ||
        fail "the web did not rotate the secret"
    [ "$(mount_post yes /home/naos/.beta/token.json)" = "$web/secrets/beta-token" ] ||
        fail "the web did not change the path"
    [ -z "$(mount_post yes /home/naos/.claude/settings.json "$TEMP_DIR/secrets-mount.html")" ] ||
        fail "the web took a path the api refuses"
    mount_is /home/naos/.beta/token.json || fail "a refused path changed the mount"
    curl -fsS "$web/secrets/beta-token" >"$TEMP_DIR/secrets-card.html"
    [ "$(mount_post no /run/secrets/ignored)" = "$web/secrets/beta-token" ] ||
        fail "the web did not remove the mount"
    mount_is "" || fail "the mount was not removed"
    acurl -fsS "$api/api/v1/secrets/beta-token" | "$VENV/bin/python" -c '
import json, sys
row = json.load(sys.stdin)
if row["rotated_at"] is None or row["expires_at"] is None or "value" in row:
    sys.exit(f"the secret the web made is wrong: {row}")
'
    curl -fsS "$web/secrets" >"$TEMP_DIR/secrets-list.html"
    curl -fsS "$web/secrets/beta-token/events" >"$TEMP_DIR/secrets-events.html"
    curl -fsS "$web/secrets/alpha-token/used" >"$TEMP_DIR/secrets-used.html"
    curl -fsS -X POST "$web/secrets/alpha-token/delete" >"$TEMP_DIR/secrets-refused.html"
    acurl -fsS "$api/api/v1/audit?secret=beta-token" >"$TEMP_DIR/secrets-audit.html"
    [ "$(curl -fsS -o /dev/null -w '%{redirect_url}' -X POST "$web/secrets/beta-token/delete")" = \
        "$web/secrets" ] || fail "the web did not delete the unused secret"
    "$VENV/bin/python" - "$TEMP_DIR" "$run" "$first" "$second" "$secret" "$operator" <<'PY' || fail "the secrets page is wrong"
import sys
temp, run, *secrets = sys.argv[1:]
wanted = {
    "list": ["beta-token", "alpha-token", "tile__number"],
    "events": ["secret_created", "secret_rotated", "secret_mount_changed"],
    "mount": ["/home/naos/.claude holds settings and cannot be mounted over", "Save mount"],
    "card": ["/home/naos/.beta/token.json", "/secrets/beta-token/mount"],
    "used": ["mcp registry", "server alpha", run],
    "refused": ["alpha-token cannot be deleted", "Refused: a policy, a server or a Run still names this secret."],
    "audit": ["secret_created", "secret_rotated", "secret_mount_changed"],
}
for name, texts in wanted.items():
    body = open(f"{temp}/secrets-{name}.html").read()
    missing = [text for text in texts if text not in body]
    if missing:
        sys.exit(f"secrets {name} is missing {missing}")
    if any(value in body for value in secrets) or "Bearer" in body:
        sys.exit(f"secrets {name} carries a credential")
PY
}

# Where every side Run has its secret mounted: one path, and a value of its own in each.
side_file=/home/naos/.side/token

# A Run of its own through the api: no workspace, and one mcp policy that grants one mounted secret
# and names the registry server the first Run names too. Prints the id of the Run.
side_run() {
    local policy
    acurl -fsS "$api/api/v1/secrets" -o /dev/null \
        -d "{\"name\": \"$1\", \"value\": \"$2\", \"mount\": \"$side_file\"}"
    policy="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mcp", "document": {"rules": [
  {"server": "alpha", "tool": "search", "effect": "allow"},
  {"server": "secrets", "tool": "list", "effect": "allow"},
  {"server": "secrets", "tool": "get", "effect": "allow", "arguments": {"name": {"equals": "$1"}}}
]}}
EOF
    )"
    acurl -fsS -H "Idempotency-Key: $1" "$api/api/v1/runs" -d @- <<EOF | field id
{"image": {"id": "naos-agents", "digest": "$digest"}, "timeout": 3600,
 "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8}, "mcp": {"policy": "$policy"},
 "model": {"policy": "$model_policy"}}
EOF
}

vm_dir_of() {
    local meta
    meta="$(grep -ls "\"run_id\":\"$1\"" "$TEMP_DIR"/runs/*/vm.json | head -n1 || true)"
    [ -z "$meta" ] || dirname "$meta"
}

side_booted() {
    local dir status
    status="$(run="$1" run_status)"
    [ "$status" != FAILED ] || fail "run $1 failed to boot"
    dir="$(vm_dir_of "$1")"
    if [ -n "$dir" ] && grep -s 'naos-probe fail' "$dir/boot.log" >&2; then
        fail "the probe of run $1 failed"
    fi
    [ "$status" = STARTED ] && [ -n "$dir" ] && grep -qs naos-ready "$dir/boot.log" &&
        grep -qs 'naos-probe ok' "$dir/boot.log"
}

# One secrets__get as a guest sends it; a third argument forges that Run's id around the call.
get_secret() {
    local forged=""
    [ -z "${3:-}" ] || forged=",\"run_id\":\"$3\",\"_meta\":{\"run_id\":\"$3\"}"
    printf '{"jsonrpc":"2.0","id":%s,"run_id":"%s","method":"tools/call","params":{"name":"secrets__get","arguments":{"name":"%s"}%s}}' \
        "$1" "${3:-none}" "$2" "$forged"
}

# What a Run asks its own broker beside another Run: its secret, the other's, the other's again
# with that Run's id forged into the request, and the server both Runs name.
side_guest() {
    local own="$1" name="$2" foreign="$3" other="$4" id="$5"
    run="$own" console_log="$TEMP_DIR/side-$own.log" guest \
        "cat > /tmp/rpc <<'JSON'" \
        "{\"jsonrpc\":\"2.0\",\"id\":$((id + 1)),\"method\":\"tools/call\",\"params\":{\"name\":\"secrets__list\",\"arguments\":{}}}" \
        "$(get_secret $((id + 2)) "$name")" \
        "$(get_secret $((id + 3)) "$foreign")" \
        "$(get_secret $((id + 4)) "$foreign" "$other")" \
        "{\"jsonrpc\":\"2.0\",\"id\":$((id + 5)),\"method\":\"tools/call\",\"params\":{\"name\":\"alpha__search\",\"arguments\":{}}}" \
        "JSON" \
        "{ cat /tmp/rpc; sleep 20; } | naos-mcp" \
        "$(read_mount "$id")" \
        "echo x 2>/dev/null >$side_file; printf 'WRITE-%s-%s\\n' $id \$?" \
        "echo NAOS-SMOKE-SIDE-$id"
}

# Typed in a guest: prints a hash of its mounted secret. The typed line itself never matches.
read_mount() {
    printf '%s' "printf 'MOUNT-%s-%s\\n' $1 \"\$(sha256sum <$side_file | cut -c1-32)\""
}

# The guest of a Run read exactly this value from its mounted file.
mounted_value() {
    local hash
    hash="$(printf '%s' "$3" | sha256sum | cut -c1-32)"
    grep -q "MOUNT-$2-$hash" "$TEMP_DIR/side-$1.log" ||
        fail "run $1 did not read its own mounted secret ($2)"
}

# What the api stored of one runner event about the mounted secret of one Run.
mount_events() {
    acurl -fsS "$api/api/v1/audit?event=$2&run_id=$1&secret=$3" |
        "$VENV/bin/python" -c 'import json, sys; print(len(json.load(sys.stdin)))'
}

mount_reported() {
    [ "$(mount_events "$1" secret_mounted "$2")" -eq 1 ] &&
        [ "$(mount_events "$1" secret_file_read "$2")" -ge 1 ]
}

run_failed() {
    [ "$(run="$1" run_status)" = FAILED ]
}

mounts_gone() {
    ! pgrep -f -- "mount-secrets $TEMP_DIR/runs" >/dev/null
}

# The secret reads the runner decided for one Run, by name and decision.
secret_reads() {
    grep '"event":"secret_read"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$1\"" |
        grep -cF -- "\"name\":\"$2\",\"decision\":\"$3\"" || true
}

# The runner let go of a Run once the gate of that Run logs that it holds no credential.
released() {
    grep '"event":"mcp_credentials_updated"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$1\"" |
        grep -q '"names":""'
}

attached_again() {
    [ "$(events mcp_attached)" -ge "$1" ]
}

# One of the two Runs after its guest typed `rounds` times: its own secret came back, the other's
# never did, and every read was decided under its own Run id.
check_side() {
    local run_id="$1" name="$2" foreign="$3" value="$4" other_value="$5" rounds="$6"
    local log="$TEMP_DIR/side-$run_id.log"
    grep -qF -- "$value" "$log" || fail "run $run_id did not read its own secret"
    if grep -qF -- "$other_value" "$log"; then
        fail "run $run_id read the secret of the other run"
    fi
    [ "$(secret_reads "$run_id" "$name" allow)" -ge "$rounds" ] ||
        fail "run $run_id has no allowed secret_read of $name"
    [ "$(secret_reads "$run_id" "$foreign" deny)" -ge $((rounds * 2)) ] ||
        fail "run $run_id was not refused $foreign, the forged request included"
    [ "$(secret_reads "$run_id" "$foreign" allow)" -eq 0 ] ||
        fail "run $run_id was allowed the secret of the other run"
    [ "$(grep '"event":"mcp_call"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$run_id\"" |
        grep -c '"server":"alpha","tool":"search"')" -ge "$rounds" ] ||
        fail "run $run_id did not reach the server both runs name"
}

# Two Runs on the one runner at the same time, before and after a restart of the runner, and
# then one of them stopping while the other keeps what it holds.
check_isolation() {
    local first second first_value second_value typing attached id run_id value rounds=0
    first_value="$(token)"
    second_value="$(token)"
    first="$(side_run side-a-key "$first_value")"
    second="$(side_run side-b-key "$second_value")"
    wait_for 300 side_booted "$first"
    wait_for 300 side_booted "$second"
    for id in 40 50; do
        rounds=$((rounds + 1))
        side_guest "$first" side-a-key side-b-key "$second" "$id" &
        typing=$!
        side_guest "$second" side-b-key side-a-key "$first" "$id"
        wait "$typing"
        for run_id in "$first" "$second"; do
            grep -q "NAOS-SMOKE-SIDE-$id" "$TEMP_DIR/side-$run_id.log" ||
                fail "the guest of run $run_id did not finish"
        done
        check_side "$first" side-a-key side-b-key "$first_value" "$second_value" "$rounds"
        check_side "$second" side-b-key side-a-key "$second_value" "$first_value" "$rounds"
        mounted_value "$first" "$id" "$first_value"
        mounted_value "$second" "$id" "$second_value"
        for run_id in "$first" "$second"; do
            grep -q "WRITE-$id-1" "$TEMP_DIR/side-$run_id.log" ||
                fail "run $run_id could write to its mounted secret"
        done
        if [ "$id" = 40 ]; then
            echo "restarting the agent under both runs..."
            attached="$(events mcp_attached)"
            kill -- "-$agent"
            wait_for 30 agent_gone
            start_agent
            wait_for 60 enrolled
            wait_for 120 attached_again $((attached + 2))
        fi
    done
    for value in "$first_value" "$second_value"; do
        if grep -rqF --exclude=console.log -- "$value" "$TEMP_DIR/agent.log" "$TEMP_DIR/state" "$TEMP_DIR/runs"; then
            fail "a secret value of a side run reached the runner log or its state"
        fi
    done
    wait_for 60 mount_reported "$first" side-a-key
    wait_for 60 mount_reported "$second" side-b-key
    echo "stopping one of the two runs, the other keeps going..."
    web_post "$first" stop >/dev/null
    wait_for 120 released "$first"
    if released "$second"; then
        fail "stopping one run let go of the gate of the other"
    fi
    run="$second" console_log="$TEMP_DIR/side-$second.log" guest \
        "cat > /tmp/rpc <<'JSON'" \
        "$(get_secret 61 side-b-key)" \
        "JSON" \
        "{ cat /tmp/rpc; sleep 5; } | naos-mcp" \
        "$(read_mount 62)" \
        "echo NAOS-SMOKE-KEPT"
    grep -q NAOS-SMOKE-KEPT "$TEMP_DIR/side-$second.log" ||
        fail "the guest of the kept run did not finish"
    [ "$(secret_reads "$second" side-b-key allow)" -ge 3 ] ||
        fail "the run that kept going lost its secret"
    mounted_value "$second" 62 "$second_value"
    echo "killing the secret mount of the other run, which has to end its vm..."
    pkill -KILL -f -- "mount-secrets $(vm_dir_of "$second")/" ||
        fail "run $second has no secret mount to kill"
    wait_for 60 run_failed "$second"
    wait_for 120 released "$second"
    wait_for 60 mounts_gone
}

# A Run with that agent and no workspace. The api sorts providers by name, so anthropic is first.
agent_run() {
    acurl -fsS -H "Idempotency-Key: agent-$1${2:+-$2}" "$api/api/v1/runs" -d @- <<EOF | field id
{"harness": "$1", "image": {"id": "naos-agents", "digest": "$digest"}, "timeout": 3600,
 "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8}, "model": {"policy": "$agents_policy"},
 "mcp": {"policy": "$agents_gates"}, "merge": {"policy": "never"}}
EOF
}

# The id of the one profile on stdin, which has that agent.
profile_with() {
    "$VENV/bin/python" -c '
import json, sys
(row,) = json.load(sys.stdin)
if row["spec"].get("harness") != sys.argv[1]:
    sys.exit(f"the profile should have the agent {sys.argv[1]}: {row}")
print(row["id"])
' "$1"
}

# The same from a profile with another agent: the dialog changes it and updates the profile.
agent_run_web() {
    local saved draft
    local spec=(
        --data-urlencode "cpu=2" --data-urlencode "memory_mib=2048"
        --data-urlencode "disk_gib=8" --data-urlencode "timeout=3600"
        --data-urlencode "merge=never" --data-urlencode "model=$agents_policy"
        --data-urlencode "mcp=$agents_gates"
    )
    curl -fsS -o /dev/null "$web/profiles/new" "${spec[@]}" \
        --data-urlencode "mode=new" --data-urlencode "name=agents" \
        --data-urlencode "harness=opencode"
    saved="$(acurl -fsS "$api/api/v1/profiles?q=agents" | profile_with opencode)"
    draft=(
        "${spec[@]}" --data-urlencode "key=$(token)" --data-urlencode "profile=$saved"
        --data-urlencode "mode=update" --data-urlencode "harness=$1"
        --data-urlencode "image=auto" --data-urlencode "runner=auto"
    )
    curl -fsS "$web/runs/new/review" "${draft[@]}" >"$TEMP_DIR/agent-review.html"
    grep -q 'OpenCode .* Pi' "$TEMP_DIR/agent-review.html" ||
        fail "the dialog does not list the changed agent"
    curl -fsS -o /dev/null "$web/runs/new" "${draft[@]}"
    [ "$(acurl -fsS "$api/api/v1/profiles?q=agents" | profile_with "$1")" = "$saved" ] ||
        fail "the dialog did not save the changed agent into its profile"
    acurl -fsS "$api/api/v1/runs" | "$VENV/bin/python" -c '
import json, sys
runs = [row for row in json.load(sys.stdin) if row["profile_id"] == sys.argv[1]]
if [row["spec"].get("harness") for row in runs] != [sys.argv[2]]:
    sys.exit(f"the dialog should have made one run with {sys.argv[2]}, got {runs}")
print(runs[0]["id"])
' "$saved" "$1"
}

# Prints which agent the session of a Run started and whether it still runs, then the answers of
# the calls, each NAME-PROVIDER=COMMAND. The agent keeps running and one more MCP client stays
# connected, since all of them share the gate port. A typed line never holds what it prints;
# a line in `after` runs after the calls.
agent_guest() {
    local run_id="$1" harness="$2" call
    local calls=()
    shift 2
    for call in "$@"; do
        calls+=("say ${call%%=*} ${call#*=}")
    done
    # shellcheck disable=SC2016  # the guest shell expands these, not this one
    run="$run_id" console_log="$TEMP_DIR/agent-$harness.log" guest_wait=45 guest \
        "cat > /tmp/agent.sh <<'SH'" \
        "session() { tmux display -p -t agent:0 \"#{\$1}\" | tr -d '\"'; }" \
        'started=$(session pane_start_command)' \
        'state=ended; pgrep -P "$(session pane_pid)" > /dev/null && state=running' \
        'echo "SESSION ${started%%;*} $state"' \
        'sleep 600 | naos-mcp > /dev/null &' \
        'cd /tmp' \
        'say() {' \
        'name=$1; shift' \
        'out=$(timeout 60 "$@" 2>&1 < /dev/null)' \
        'case $out in' \
        '*"${name#*-}-said-hi-with-gates"*) echo "SAID $name" ;;' \
        '*) echo "FAILED $name"; echo "$out" | tail -n 5 ;;' \
        'esac' \
        '}' \
        "${calls[@]}" \
        ${after:+"$after"} \
        'echo "AGENT-$((6 * 7))-DONE"' \
        "SH" \
        "bash /tmp/agent.sh"
}

# The calls of one Run to one provider that the model gateway decided like that.
agent_calls() {
    grep '"event":"model_call"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$1\"" |
        grep "\"provider\":\"$2\"" | grep -c "\"decision\":\"$3\"" || true
}

# The agent of the Run called the model its policy starts it on, not the first one by name.
started_on() {
    grep '"event":"model_call"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$1\"" |
        grep '"decision":"allow"' | grep -q "\"model\":\"$2\""
}

# The session ran its agent, every message was answered through the gateway and none was refused.
check_agent() {
    local run_id="$1" harness="$2" started="$3" name
    local log="$TEMP_DIR/agent-$harness.log"
    local console_log="$log"
    shift 3
    grep -q 'AGENT-42-DONE' "$log" || fail "the guest of the $harness run did not finish"
    grep -q "SESSION $started running" "$log" || fail "the $harness run does not run $started"
    for name in "$@"; do
        grep -q "SAID $name" "$log" || {
            grep -a -A5 "FAILED $name" "$log" >&2 || true
            fail "no answer to $name"
        }
        [ "$(agent_calls "$run_id" "${name#*-}" allow)" -ge 1 ] ||
            fail "the answer to $name did not come through the model gateway"
    done
    # Claude Code also sends HEAD /api/hello, which names no model and is refused like any other path.
    if grep '"event":"model_call"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$run_id\"" |
        grep '"decision":"deny"' |
        grep -v '"provider":"unknown","model":"none",.*"category":"invalid"' >&2; then
        fail "the model gateway refused a call of $harness"
    fi
}

# Without the agent it is told, the image says so and powers off; it never starts another one.
check_unknown_agent() {
    local disk="$TEMP_DIR/runs/images/sha256-${digest#sha256:}.qcow2" session
    for session in '{"agent":"kiro"}' '{"run_id":"none"}'; do
        timeout 180 qemu-system-x86_64 -enable-kvm -cpu host -m 2048 -smp 2 \
            -drive "file=$disk,if=virtio,snapshot=on" \
            -fw_cfg "name=opt/naos/session,string=${session//,/,,}" \
            -nic none -display none -serial null \
            -serial "file:$TEMP_DIR/unknown.log" </dev/null ||
            fail "a vm without its agent did not power off"
        grep -q "naos-session: this image has no agent '.*', powering off" \
            "$TEMP_DIR/unknown.log" || fail "a vm without its agent did not say so"
    done
}

# A Run that serves answers A2A on vsock port 5000 and runs each task with its agent headless;
# without a model goose ends the task at once, which is enough to see it ran.
check_a2a_guest() {
    local disk="$TEMP_DIR/runs/images/sha256-${digest#sha256:}.qcow2" vm
    local cid=$((100000 + RANDOM))
    local session='{"agent":"goose","a2a_serve":{"max_tasks":1,"task_timeout_seconds":120}}'
    qemu-system-x86_64 -enable-kvm -cpu host -m 2048 -smp 2 \
        -drive "file=$disk,if=virtio,snapshot=on" \
        -fw_cfg "name=opt/naos/session,string=${session//,/,,}" \
        -device "vhost-vsock-pci,guest-cid=$cid" \
        -nic none -display none -serial null \
        -serial "file:$TEMP_DIR/a2a-guest.log" </dev/null &
    vm=$!
    if ! "$VENV/bin/python" - "$cid" <<'EOF'; then
import json, socket, sys, time

cid = int(sys.argv[1])

def exchange(head, body=b""):
    deadline = time.monotonic() + 240
    while True:
        try:
            with socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as sock:
                sock.settimeout(30)
                sock.connect((cid, 5000))
                sock.sendall(head + body)
                raw = b""
                while data := sock.recv(65536):
                    raw += data
            return json.loads(raw.partition(b"\r\n\r\n")[2])
        except (OSError, ValueError):
            if time.monotonic() > deadline:
                raise
            time.sleep(2)

def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    head = (
        "POST / HTTP/1.1\r\nHost: agent\r\nContent-Type: application/json\r\n"
        f"A2A-Version: 1.0\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    )
    return exchange(head.encode(), body)

card = exchange(b"GET /.well-known/agent-card.json HTTP/1.1\r\nHost: agent\r\nConnection: close\r\n\r\n")
assert card["name"] == "naos-goose", card
message = {"role": "ROLE_USER", "messageId": "a2atask_alpha", "parts": [{"text": "say hi"}]}
task = rpc("SendMessage", {"message": message})["result"]["task"]
deadline = time.monotonic() + 180
while task["status"]["state"] in ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"):
    assert time.monotonic() < deadline, task
    time.sleep(2)
    task = rpc("GetTask", {"id": task["id"]})["result"]
assert "exitCode" in task["metadata"], task
assert "goose" in task["artifacts"][0]["parts"][0]["text"], task
assert rpc("CancelTask", {"id": task["id"]})["error"]["code"] == -32002
print("a2a guest:", task["status"]["state"], task["metadata"]["exitCode"])
EOF
        kill "$vm" 2>/dev/null
        wait "$vm" 2>/dev/null
        fail "the serving agent did not answer over vsock"
    fi
    kill "$vm" 2>/dev/null
    wait "$vm" 2>/dev/null || true
}

# A Run of goose that serves or calls another Run's agent; the mounts are optional.
peer_run() {
    local mounts=""
    [ -z "${4:-}" ] || mounts="\"mounts\": {\"policy\": \"$4\"},"
    acurl -fsS -H "Idempotency-Key: peer-$1" "$api/api/v1/runs" -d @- <<EOF | field id
{"harness": "goose", "image": {"id": "naos-agents", "digest": "$digest"}, "timeout": 3600,
 "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8}, "model": {"policy": "$agents_policy"},
 "mcp": {"policy": "$3"}, "a2a": {"policy": "$2"}, $mounts "merge": {"policy": "never"}}
EOF
}

# The audit of the API keeps a task's steps and never its text or answer.
peer_audited() {
    local events
    events="$(acurl -fsS "$api/api/v1/runs/$1/events?limit=10000")"
    grep -q "\"event\": *\"$2\"" <<<"$events" || return 1
    ! grep -q 'say hi\|naos-slow-task\|said-hi' <<<"$events" || fail "the audit of $1 holds a task's words"
}

# One Run serves goose as reviewer to the a2a policy of another: a task comes back with the
# serving agent's answer through the API, a slow one is canceled in the serving guest, and the
# same Run under a policy the serve does not accept is refused.
check_run_peers() {
    local caller stranger serving gates mounts first second
    caller="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "a2a", "document": {"peers": [{"name": "rev", "run": "reviewer"}], "max_tasks": 2}}' | field id)"
    stranger="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "a2a", "document": {"peers": [{"name": "rev", "run": "reviewer"}], "max_tasks": 1}}' | field id)"
    serving="$(
        curl -fsS -o /dev/null -w '%{redirect_url}' -X POST "$web/policies/new" \
            --data-urlencode "kind=a2a" --data-urlencode "name=a2a_reviewer" \
            --data-urlencode "max_tasks=4" --data-urlencode "serve_name=reviewer" \
            --data-urlencode "accept.$caller=on" --data-urlencode "serve_tasks=1" \
            --data-urlencode "serve_timeout=300"
    )"
    serving="${serving##*/}"
    [ "${serving#a2apol_}" != "$serving" ] || fail "the web did not create the serving a2a policy"
    curl -fsS "$web/policies/$serving" | grep -qF 'SERVES · reviewer' ||
        fail "the web does not show what the a2a policy serves"
    gates="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "mcp", "document": {"rules": [{"server": "a2a", "tool": "*", "effect": "allow"}]}}' | field id)"
    mounts="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mount", "document": {"workspace": {"host_path": "$TEMP_DIR/workspaces/beta", "mode": "rw"}}}
EOF
    )"
    second="$(peer_run serving "$serving" "$agents_gates")"
    first="$(peer_run caller "$caller" "$gates" "$mounts")"
    wait_for 300 side_booted "$second"
    wait_for 300 side_booted "$first"
    a2a_guest "$first" peer
    for seen in TASK_STATE_COMPLETED openai-said-hi PEER-STOP TASK_STATE_CANCELED; do
        grep -q -- "$seen" "$TEMP_DIR/a2a.log" ||
            fail "the task to another run did not show $seen: $(grep -a 'PEER-' "$TEMP_DIR/a2a.log" | tail -c 2000)"
    done
    grep '"event":"a2a_task_sent"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$first\"" |
        grep -q '"skill":"run"' || fail "the runner did not audit the task to another run"
    acurl -fsS "$api/api/v1/runs/$first/policies" -o /dev/null \
        -d "{\"kind\": \"a2a\", \"policy_id\": \"$stranger\"}"
    a2a_guest "$first" refused
    grep -q 'do not accept the a2a policy' "$TEMP_DIR/a2a.log" ||
        fail "a caller the serve does not accept was not refused: $(grep -a 'PEER-' "$TEMP_DIR/a2a.log" | tail -c 2000)"
    wait_for 60 peer_audited "$first" a2a_run_task_ended
    wait_for 60 peer_audited "$second" a2a_run_task_taken
    curl -fsS "$web/runs/$second" | grep -qF 'A2A · serves reviewer' ||
        fail "the web does not show the name the run serves"
    curl -fsS "$web/runs/$second" | grep -qF 'COMPLETED' ||
        fail "the web does not show the tasks the run served"
    curl -fsS "$web/runs/$first" | grep -qF 'sent to' ||
        fail "the web does not show the tasks the run sent"
    stop_agents "$first" "$second"
}

# Every agent a profile can name, at most two Runs at a time.
check_agents() {
    local first second typing
    # The openai url ends in its version, so the gateway leaves /v1 out of the path.
    agents_policy="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "model", "document": {"providers": [
  {"name": "anthropic", "api": "anthropic", "url": "https://anthropic.example.com:$stub_port",
   "credential": "anthropic-key", "models": ["beta-large", "beta-lite"]},
  {"name": "gemini", "api": "gemini", "url": "https://gemini.example.com:$stub_port/v1beta/openai",
   "credential": "openai-key", "models": ["gamma-pro"]},
  {"name": "openai", "api": "openai", "url": "https://openai.example.com:$stub_port/v1",
   "credential": "openai-key", "models": ["alpha-mini", "gpt-6-sol"]}
], "start": {"claude": "beta-lite", "goose": "alpha-mini"},
 "max_input_tokens": 10000000, "max_output_tokens": 1000000}}
EOF
    )"
    agents_gates="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mcp", "document": {"rules": [
  {"server": "secrets", "tool": "list", "effect": "allow"}
]}}
EOF
    )"

    first="$(agent_run goose)"
    second="$(agent_run claude)"
    wait_for 300 side_booted "$first"
    wait_for 300 side_booted "$second"
    agent_guest "$first" goose \
        "goose-openai=goose run --no-session -t hi" \
        "goose-anthropic=env GOOSE_PROVIDER=anthropic GOOSE_MODEL=beta-large goose run --no-session -t hi" &
    typing=$!
    # By default a single message can leave before Claude Code has connected its MCP server.
    # shellcheck disable=SC2016  # the guest shell expands it, not this one
    after='grep -q "hooks module flightdeck@naos loaded" /tmp/claude.log && echo "FLIGHTDECK-$((6 * 7))"' \
        agent_guest "$second" claude \
        "claude-anthropic=env MCP_CONNECTION_NONBLOCKING=0 claude -p hi --debug-file /tmp/claude.log"
    wait "$typing"
    check_agent "$first" goose "goose session" goose-anthropic goose-openai
    check_agent "$second" claude claude claude-anthropic
    grep -q FLIGHTDECK-42 "$TEMP_DIR/agent-claude.log" || fail "Claude Code did not load Flightdeck"
    started_on "$first" alpha-mini || fail "goose did not start on the start model of its policy"
    started_on "$second" beta-lite || fail "Claude Code did not start on the start model of its policy"
    stop_agents "$first" "$second"

    first="$(agent_run opencode)"
    second="$(agent_run_web pi)"
    wait_for 300 side_booted "$first"
    wait_for 300 side_booted "$second"
    agent_guest "$first" opencode \
        "opencode-anthropic=opencode run hi" \
        "opencode-openai=opencode run -m naos/alpha-mini hi" &
    typing=$!
    agent_guest "$second" pi \
        "pi-anthropic=pi -p --no-session hi" \
        "pi-openai=pi -p --no-session --model naos/alpha-mini hi"
    wait "$typing"
    check_agent "$first" opencode opencode opencode-anthropic opencode-openai
    check_agent "$second" pi pi pi-anthropic pi-openai
    stop_agents "$first" "$second"

    # Codex sends its tools in another way to gpt-6-sol, which it knows.
    first="$(agent_run codex)"
    second="$(agent_run kimi)"
    wait_for 300 side_booted "$first"
    wait_for 300 side_booted "$second"
    agent_guest "$first" codex \
        "codex-openai=codex exec --skip-git-repo-check hi" \
        "codexlite-openai=codex exec --skip-git-repo-check -m gpt-6-sol hi" &
    typing=$!
    agent_guest "$second" kimi \
        "kimi-anthropic=kimi -p hi" \
        "kimi-openai=kimi -m alpha-mini -p hi"
    wait "$typing"
    check_agent "$first" codex codex codex-openai codexlite-openai
    check_agent "$second" kimi kimi kimi-anthropic kimi-openai
    stop_agents "$first" "$second"

    # Gemini CLI leaves MCP tools that ask first out of a single message, unless told otherwise.
    first="$(agent_run gemini)"
    wait_for 300 side_booted "$first"
    agent_guest "$first" gemini \
        "gemini-gemini=gemini --skip-trust --allowed-mcp-server-names naos -p hi"
    check_agent "$first" gemini gemini gemini-gemini
    stop_agents "$first"

    echo "logging Claude Code in with the token of a subscription..."
    check_subscription

    echo "calling an MCP server on the runner's host over plain http..."
    check_local_mcp

    echo "booting the image without an agent it has..."
    check_unknown_agent

    echo "serving the agent of a Run over vsock..."
    check_a2a_guest

    echo "handing a task to the agent another Run serves..."
    check_run_peers
}

# Claude Code logs in with the mounted token of a subscription, which the gateway passes on as it
# is and refuses in any other form.
check_subscription() {
    local run_id agents_policy agents_gates
    acurl -fsS "$api/api/v1/secrets" -o /dev/null -d @- <<EOF
{"name": "claude-token", "value": "$subscription_token", "mount": "/run/secrets/claude-token"}
EOF
    agents_policy="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "model", "document": {"providers": [
  {"name": "claude", "api": "anthropic", "url": "https://api.anthropic.com:$stub_port",
   "credential": "claude-token", "models": ["delta-max"], "subscription": true}
], "max_input_tokens": 10000000, "max_output_tokens": 1000000}}
EOF
    )"
    agents_gates="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mcp", "document": {"rules": [
  {"server": "secrets", "tool": "list", "effect": "allow"},
  {"server": "secrets", "tool": "get", "effect": "allow", "arguments": {"name": {"equals": "claude-token"}}}
]}}
EOF
    )"
    run_id="$(agent_run claude subscription)"
    wait_for 300 side_booted "$run_id"
    agent_guest "$run_id" claude \
        "subscription-claude=env MCP_CONNECTION_NONBLOCKING=0 claude -p hi --model delta-max"
    check_agent "$run_id" claude claude subscription-claude
    # shellcheck disable=SC2016  # the guest shell expands it, not this one
    after='env -u ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat-alpha timeout 60 /usr/local/lib/naos-agents/node_modules/.bin/claude -p hi --model delta-max > /dev/null 2>&1; echo "WRONG-$((6 * 7))-DONE"' \
        agent_guest "$run_id" claude
    grep -q WRONG-42-DONE "$TEMP_DIR/agent-claude.log" || fail "the guest did not try another token"
    grep '"event":"model_call"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$run_id\"" |
        grep -q '"provider":"claude",.*"decision":"deny".*"category":"credential"' ||
        fail "the gateway did not refuse another token"
    ! grep -qF -- "$subscription_token" "$TEMP_DIR/agent.log" "$TEMP_DIR/api.log" ||
        fail "the token of the subscription reached a log"
    stop_agents "$run_id"
}

# A server on the runner's loopback answers over plain http; naos's own API and web never do.
check_local_mcp() {
    local run_id name agents_gates
    local mcp_port
    mcp_port="$("$VENV/bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    "$VENV/bin/python" "$ROOT/make/tests/stub_provider.py" mcp "$mcp_port" >>"$TEMP_DIR/stub.log" 2>&1 &
    local_mcp=$!
    for name in "local=http://127.0.0.1:$mcp_port/mcp" "naosapi=$api/mcp" "naosweb=$web/mcp"; do
        acurl -fsS "$api/api/v1/mcp-servers" -o /dev/null \
            -d "{\"name\": \"${name%%=*}\", \"url\": \"${name#*=}\"}"
    done
    agents_gates="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mcp", "document": {"rules": [
  {"server": "local", "tool": "search", "effect": "allow"},
  {"server": "naosapi", "tool": "search", "effect": "allow"},
  {"server": "naosweb", "tool": "search", "effect": "allow"}
]}}
EOF
    )"
    run_id="$(agent_run goose local)"
    wait_for 300 side_booted "$run_id"
    run="$run_id" console_log="$TEMP_DIR/local-mcp.log" guest \
        "cat > /tmp/rpc <<'JSON'" \
        '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"local__search","arguments":{}}}' \
        '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"naosapi__search","arguments":{}}}' \
        '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"naosweb__search","arguments":{}}}' \
        "JSON" \
        "{ cat /tmp/rpc; sleep 10; } | naos-mcp"
    grep -q '"id":2,.*local-found' "$TEMP_DIR/local-mcp.log" ||
        fail "the server on the runner's loopback did not answer"
    for name in naosapi naosweb; do
        grep '"event":"mcp_call"' "$TEMP_DIR/agent.log" | grep -q "\"server\":\"$name\",\"tool\":\"search\"" ||
            fail "the runner logged no call of $name"
    done
    [ "$(grep '"event":"network_denied"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$run_id\"" |
        grep -c 'a service of naos')" -ge 2 ] || fail "the runner did not refuse the api and the web"
    grep '"event":"network_allowed"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$run_id\"" |
        grep -q "\"host\":\"127.0.0.1:$mcp_port\".*\"rule\":\"unsecured\"" ||
        fail "the call of the local server was not audited"
    ! grep -q '"POST /mcp HTTP' "$TEMP_DIR/api.log" "$TEMP_DIR/web.log" || fail "a Run reached the api or the web"
    stop_agents "$run_id"
    kill "$local_mcp" 2>/dev/null || true
}

run_completed() {
    [ "$(run="$1" run_status)" = COMPLETED ]
}

checkpoint_is() {
    [ "$(acurl -fsS "$api/api/v1/runs/$1/checkpoints/$2" | field status)" = "$3" ]
}

run_is() {
    [ "$(run="$1" run_status)" = "$2" ]
}

# The entries of a checkpoint or of the final merge, as `path change skipped_before` lines.
entries_of() {
    acurl -fsS "$1" | "$VENV/bin/python" -c '
import json, sys
for entry in json.load(sys.stdin)["entries"]:
    print(entry["path"], entry["change"], bool(entry.get("skipped_before")))
'
}

# A Run merges part of its work while it keeps writing: the merged file reaches the host at once,
# and the final diff holds only the rest, the file left out flagged as skipped before.
check_checkpoint() {
    local beta="$TEMP_DIR/workspaces/beta" log="$TEMP_DIR/checkpoint.log" mount run_id seq path
    mkdir -p "$beta"
    printf 'kept\n' >"$beta/kept.txt"
    mount="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mount", "document": {"workspace": {"host_path": "$beta", "mode": "rw"}}}
EOF
    )"
    run_id="$(
        acurl -fsS -H "Idempotency-Key: checkpoint" "$api/api/v1/runs" -d @- <<EOF | field id
{"image": {"id": "naos-agents", "digest": "$digest"}, "timeout": 3600,
 "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8},
 "mounts": {"policy": "$mount"}, "model": {"policy": "$model_policy"}, "merge": {"policy": "ask"}}
EOF
    )"
    wait_for 300 side_booted "$run_id"
    if [ "$(acurl -fsS "$api/api/v1/images/naos-agents" | field checkpoint)" != True ]; then
        [ "$(acurl -s -o /dev/null -w '%{http_code}' -X POST \
            "$api/api/v1/runs/$run_id/checkpoints")" = 409 ] ||
            fail "a checkpoint was accepted on an image that cannot freeze its workspace"
        curl -fsS "$web/runs/$run_id" | grep -qF "cannot freeze its disk" ||
            fail "the web offers merge now on an image that cannot freeze its workspace"
        echo "the image cannot freeze its workspace, the checkpoint is refused and not tried" >&2
        web_post "$run_id" stop >/dev/null
        wait_for 120 run_is "$run_id" WAITING_MERGE
        acurl -fsS -o /dev/null -X POST "$api/api/v1/runs/$run_id/merge/reject"
        wait_for 120 run_completed "$run_id"
        return
    fi
    run="$run_id" console_log="$log" guest_wait=5 guest \
        "cd /naos/beta" \
        "printf 'first\\n' > first.txt" \
        "printf 'second\\n' > second.txt" \
        "( while :; do date +%s%N > busy.txt; sleep 0.2; done ) &"
    curl -fsS "$web/runs/$run_id/checkpoint" | grep -qF "the audit keeps who asked for it" ||
        fail "the web did not confirm merge now"
    seq="$(web_post "$run_id" checkpoint)"
    seq="${seq##*/checkpoints/}"
    [ "$seq" = 1 ] || fail "merge now in the web did not open checkpoint 1"
    wait_for 120 checkpoint_is "$run_id" "$seq" waiting
    curl -fsS "$web/runs/$run_id/changes" >"$TEMP_DIR/checkpoint-web.html"
    grep -qF "Checkpoint $seq · waiting for your decision" "$TEMP_DIR/checkpoint-web.html" ||
        fail "the web does not show the checkpoint waiting"
    entries_of "$api/api/v1/runs/$run_id/checkpoints/$seq" >"$TEMP_DIR/checkpoint-entries"
    for path in first.txt second.txt busy.txt; do
        grep -q "^$path created False$" "$TEMP_DIR/checkpoint-entries" ||
            fail "the checkpoint does not hold $path as created"
    done
    grep '"event":"checkpoint_frozen"' "$TEMP_DIR/agent.log" | grep -q "\"run_id\":\"$run_id\"" ||
        fail "the runner did not audit the freeze"
    [ "$(curl -fsS -o /dev/null -w '%{redirect_url}' -X POST \
        "$web/runs/$run_id/checkpoints/$seq/merge" --data 'touched=1&path=first.txt')" = \
        "$web/runs/$run_id/checkpoints/$seq" ] || fail "the web did not send the checkpoint decision"
    wait_for 60 checkpoint_is "$run_id" "$seq" applied
    curl -fsS "$web/runs/$run_id/checkpoints/$seq" | grep -qF "Checkpoint $seq applied" ||
        fail "the web does not show the checkpoint applied"
    [ "$(cat "$beta/first.txt")" = first ] || fail "the checkpoint did not merge first.txt"
    [ ! -e "$beta/second.txt" ] || fail "the checkpoint merged a path it was not told to"
    run_is "$run_id" STARTED || fail "the checkpoint ended the run"
    # shellcheck disable=SC2016  # the guest shell expands it, not this one
    run="$run_id" console_log="$log" guest_wait=5 guest \
        'echo "CHECKPOINT-ALIVE-$((6 * 7)) $(cat /naos/beta/first.txt)"'
    grep -q 'CHECKPOINT-ALIVE-42 first' "$log" || fail "the guest did not go on after the checkpoint"
    web_post "$run_id" stop >/dev/null
    wait_for 120 run_is "$run_id" WAITING_MERGE
    entries_of "$api/api/v1/runs/$run_id/merge" >"$TEMP_DIR/final-entries"
    ! grep -q '^first.txt ' "$TEMP_DIR/final-entries" || fail "the final diff holds the merged path"
    grep -q '^second.txt created True$' "$TEMP_DIR/final-entries" ||
        fail "the path left out unchanged is not flagged skipped before"
    grep -q '^busy.txt created False$' "$TEMP_DIR/final-entries" ||
        fail "the path that changed after the checkpoint is flagged skipped before"
    curl -fsS "$web/runs/$run_id/changes" | grep -qF "LEFT OUT BEFORE · 1" ||
        fail "the web does not flag the path left out before"
    acurl -fsS -o /dev/null "$api/api/v1/runs/$run_id/merge" -d '{"paths": ["second.txt"]}'
    wait_for 120 run_completed "$run_id"
    [ "$(cat "$beta/second.txt")" = second ] || fail "the final merge did not take second.txt"
}

# naos-cli as an operator uses it, its credential kept in a state directory of its own.
# The output is handed on whole: grep -q leaves at its match and would break naos-cli's pipe.
cli() {
    local out status=0
    out="$(XDG_STATE_HOME="$TEMP_DIR/cli-state" "$ROOT/target/debug/naos-cli" "$@")" || status=$?
    [ -z "$out" ] || printf '%s\n' "$out"
    return "$status"
}

# Types into the Run's console through naos-cli attach on a terminal of its own, then detaches;
# the third argument says how naos-cli reaches the console.
cli_type() {
    XDG_STATE_HOME="$TEMP_DIR/cli-state" "$VENV/bin/python" - "$ROOT/target/debug/naos-cli" "$1" "$2" "$3" <<'PTY'
import fcntl
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time

binary, run, line, via = sys.argv[1:5]
ESCAPES = re.compile(rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b.|[\x00-\x09\x0b-\x1f\x7f]")
PRINTED = b"CLI-42"
master, slave = pty.openpty()
fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
child = subprocess.Popen([binary, "attach", run, "--via", via], stdin=slave, stdout=slave, stderr=slave)
os.close(slave)
seen = b""


def read_for(seconds: float, until: bytes | None = None) -> None:
    global seen
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        ready, _, _ = select.select([master], [], [], 0.2)
        if ready:
            try:
                seen += os.read(master, 65536)
            except OSError:
                return
        if until is not None and until in ESCAPES.sub(b"", seen):
            return


read_for(10, b"attached to")
if b"attached to" not in seen:
    sys.exit(f"naos-cli did not attach: {seen[-500:]!r}")
read_for(2)
os.write(master, b"\x02c")
read_for(3)
os.write(master, line.encode() + b"; echo CLI-$((6*7))\r")
read_for(40, PRINTED)
if PRINTED not in ESCAPES.sub(b"", seen):
    sys.exit(f"the line typed through naos-cli did not run: {seen[-500:]!r}")
os.write(master, b"\x1d")
read_for(10, b"detached from")
if child.wait(timeout=10) != 0 or b"detached from" not in seen:
    sys.exit(f"naos-cli did not detach cleanly: {seen[-500:]!r}")
if b"no direct attach" in seen:
    sys.exit(f"naos-cli fell back to the api: {seen[-500:]!r}")
PTY
}

# The runner listens for naos-cli once the API turns its direct console on, and names its certificate.
direct_console() {
    local runner="$1" port="$2"
    acurl -fsS -o /dev/null -X PUT "$api/api/v1/runners/$runner/direct-console" -d @- <<EOF
{"enabled": true, "address": "127.0.0.1", "port": $port}
EOF
}

direct_listening() {
    [ "$(acurl -fsS "$api/api/v1/runners/$1/direct-console" | field fingerprint)" != None ] &&
        "$VENV/bin/python" -c 'import socket, sys; socket.create_connection(("127.0.0.1", int(sys.argv[1])), 1)' "$2" 2>/dev/null
}

# Login, a Run from a profile, its console, a merge while it runs and the final one, all from
# naos-cli; the password is never kept and the merged paths reach the host.
check_cli() {
    local gamma="$TEMP_DIR/workspaces/gamma" state="$TEMP_DIR/cli-state/naos-cli/session.json"
    local mount run_id checkpoints runner direct_port
    cargo build -q -p naos-cli
    mkdir -p "$gamma"
    cli login --api "$api" --user admin --password-stdin <"$TEMP_DIR/operator" >/dev/null
    [ "$(stat -c %a "$state")" = 600 ] || fail "naos-cli keeps its session open to others"
    ! grep -qF "$operator" "$state" || fail "naos-cli kept the password"
    cli whoami | grep -q '^admin ' || fail "naos-cli does not know who it is"
    mount="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mount", "document": {"workspace": {"host_path": "$gamma", "mode": "rw"}}}
EOF
    )"
    acurl -fsS -o /dev/null "$api/api/v1/profiles" -d @- <<EOF
{"name": "cli-smoke", "spec": {
  "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8}, "timeout": 3600, "merge": {"policy": "ask"},
  "mounts": {"policy": "$mount"}, "model": {"policy": "$model_policy"}
}}
EOF
    cli profiles --query cli-smoke | grep -q '^cli-smoke ' || fail "naos-cli does not list the profile"
    run_id="$(cli run cli-smoke --image naos-agents --detach | tail -n1)"
    case "$run_id" in run_*) ;; *) fail "naos-cli did not start a run: $run_id" ;; esac
    wait_for 300 side_booted "$run_id"
    cli runs --state active | grep -q "^$run_id " || fail "naos-cli does not list the active run"
    runner="$(acurl -fsS "$api/api/v1/runs/$run_id" | "$VENV/bin/python" -c 'import json, sys; print(json.load(sys.stdin)["runner"]["id"])')"
    direct_port="$("$VENV/bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    direct_console "$runner" "$direct_port"
    wait_for 60 direct_listening "$runner" "$direct_port"
    cli_type "$run_id" "cd /naos/gamma && printf 'cli\\n' > cli.txt" direct ||
        fail "the console did not work straight from the runner"
    cli_type "$run_id" "printf 'more\\n' > /naos/gamma/more.txt" api ||
        fail "the console did not work through the api"
    acurl -fsS "$api/api/v1/runs/$run_id/events?limit=10000" | "$VENV/bin/python" -c '
import json, sys
rows = json.load(sys.stdin)
typing = [(row["data"]["view"], row["data"].get("mode"), row["user"]) for row in rows if row["event"] == "console_typing"]
if sorted(typing, key=str) != sorted([("terminal", "direct", "admin"), ("terminal", None, "admin")], key=str):
    sys.exit(f"naos-cli typing was not audited as the terminal: {typing}")
attached = [row["user"] for row in rows if row["event"] == "console_attached" and row["data"].get("mode") == "direct"]
if attached != ["admin"]:
    sys.exit(f"the direct attach left no audit entry: {attached}")
' || fail "the keyboard taken by naos-cli left no audit entry"
    checkpoints="$(acurl -fsS "$api/api/v1/images/naos-agents" | field checkpoint)"
    if [ "$checkpoints" = True ]; then
        cli merge "$run_id" --now --list >"$TEMP_DIR/cli-checkpoint" ||
            fail "naos-cli could not take a checkpoint"
        grep -q ' created   cli.txt$' "$TEMP_DIR/cli-checkpoint" || fail "the checkpoint list misses cli.txt"
        cli merge "$run_id" --now --diff cli.txt | grep -qx '+cli' ||
            fail "naos-cli did not show the checkpoint diff"
        cli merge "$run_id" --now --path cli.txt | grep -q '^applied 1,' ||
            fail "naos-cli did not merge the checkpoint"
        [ "$(cat "$gamma/cli.txt")" = cli ] || fail "the checkpoint did not write cli.txt"
        [ ! -e "$gamma/more.txt" ] || fail "the checkpoint merged a path it was not given"
        run_is "$run_id" STARTED || fail "the merge from naos-cli ended the run"
    fi
    acurl -fsS -o /dev/null -X PUT "$api/api/v1/runners/$runner/direct-console" \
        -d "{\"enabled\": false, \"address\": \"127.0.0.1\", \"port\": $direct_port}"
    if cli attach "$run_id" --via direct </dev/null 2>"$TEMP_DIR/cli-direct-off" ||
        ! grep -q 'answered 409: direct_console_off' "$TEMP_DIR/cli-direct-off"; then
        fail "naos-cli attached straight to a runner that is off"
    fi
    cli suspend "$run_id" >/dev/null
    wait_for 30 vm_is paused "$run_id"
    cli stop "$run_id" >/dev/null
    cli merge "$run_id" --list >"$TEMP_DIR/cli-final"
    if [ "$checkpoints" = True ]; then
        ! grep -q ' cli.txt' "$TEMP_DIR/cli-final" || fail "the final diff holds the merged path"
        grep -q 'more.txt  (left out before)$' "$TEMP_DIR/cli-final" ||
            fail "naos-cli does not flag the path left out before"
    fi
    cli merge "$run_id" --all | grep -q '^applied ' || fail "naos-cli did not apply the final merge"
    wait_for 60 run_completed "$run_id"
    [ "$(cat "$gamma/more.txt")" = more ] || fail "the final merge did not write more.txt"
    [ "$(cat "$gamma/cli.txt")" = cli ] || fail "the final merge lost cli.txt"
    cli logout >/dev/null
    [ ! -e "$state" ] || fail "naos-cli kept its session after the logout"
    ! cli whoami 2>/dev/null || fail "naos-cli answered after the logout"
}

# What QEMU says a Run's VM is doing, asked on its own monitor.
vm_is() {
    local dir
    dir="$(vm_dir_of "${2:-$run}")"
    [ -n "$dir" ] && [ "$(
        "$VENV/bin/python" - "$dir/qmp.sock" <<'QMP'
import json
import socket
import sys

with socket.socket(socket.AF_UNIX) as sock:
    sock.settimeout(10)
    sock.connect(sys.argv[1])
    stream = sock.makefile("rw")
    stream.readline()
    for command in ("qmp_capabilities", "query-status"):
        stream.write(json.dumps({"execute": command}) + "\n")
        stream.flush()
        reply = json.loads(stream.readline())
        while "return" not in reply and "error" not in reply:
            reply = json.loads(stream.readline())
print(reply["return"]["status"])
QMP
    )" = "$1" ]
}

# The VM pauses with its session, takes no checkpoint meanwhile and goes on where it stopped;
# the web suspends and naos-cli resumes, then the other way round.
check_suspend() {
    [ "$(web_post "$run" suspend)" = "$web/runs/$run" ] || fail "suspend did not return to the run"
    wait_for 30 vm_is paused
    [ "$(events vm_suspended)" -ge 1 ] || fail "vm_suspended is missing from the agent log"
    run_is "$run" STARTED || fail "a suspended run left STARTED"
    curl -fsS "$web/runs/$run" >"$TEMP_DIR/run-suspended.html"
    for text in ">SUSPENDED</span>" "hx-post=\"/runs/$run/resume\"" "paused by admin"; do
        grep -qF -- "$text" "$TEMP_DIR/run-suspended.html" || fail "the suspended run misses: $text"
    done
    acurl -sS -X POST "$api/api/v1/runs/$run/checkpoints" | grep -q '"checkpoint_run_suspended"' ||
        fail "a suspended run was given a checkpoint"
    cli runs --state active | grep -q "^$run .*SUSPENDED" || fail "naos-cli does not show the run suspended"
    sleep 5
    vm_is paused || fail "the runner let a suspended run go on"
    [ "$(cli resume "$run")" = "$run is STARTED" ] || fail "naos-cli did not resume the run"
    wait_for 30 vm_is running
    [ "$(events vm_resumed)" -ge 1 ] || fail "vm_resumed is missing from the agent log"
    cli_type "$run" "echo resumed" api || fail "the session did not go on after the resume"
    [ "$(cli suspend "$run")" = "$run is SUSPENDED" ] || fail "naos-cli did not suspend the run"
    wait_for 30 vm_is paused
    [ "$(web_post "$run" resume)" = "$web/runs/$run" ] || fail "resume did not return to the run"
    wait_for 30 vm_is running
    acurl -fsS "$api/api/v1/runs/$run/events?limit=10000" | "$VENV/bin/python" -c '
import json, sys
rows = json.load(sys.stdin)
held = [(row["event"], row["user"]) for row in rows if row["event"] in ("run_suspended", "run_resumed")]
if sorted(held) != [("run_resumed", "admin")] * 2 + [("run_suspended", "admin")] * 2:
    sys.exit(f"the suspends and resumes were not audited: {held}")
' || fail "the operator who suspended the run left no audit entry"
}

# A Run keeps its slot until it ends, and the next two need theirs.
stop_agents() {
    local run_id
    for run_id in "$@"; do
        web_post "$run_id" stop >/dev/null
        wait_for 120 run_completed "$run_id"
    done
}

share_gone() {
    ! pgrep -f -- "--socket-path=$TEMP_DIR/runs" >/dev/null
}

# The runner keeps one file: the one it downloaded from the url the api handed over.
check_image_source() {
    local store="$TEMP_DIR/runs/images" name="sha256-${digest#sha256:}.qcow2"
    [ "$(events image_cached)" -ge 1 ] || fail "the runner booted an image it did not download"
    [ "$(ls -A "$store")" = "$name" ] || fail "the runner holds an image the api did not hand over"
    [ "sha256:$(sha256sum "$store/$name" | cut -d' ' -f1)" = "$digest" ] ||
        fail "the downloaded image does not match the digest of the api"
}

# The image states the agents its build installed, each with the apis it speaks, and its console.
check_image_agents() {
    acurl -fsS "$api/api/v1/images/naos-agents" | "$VENV/bin/python" -c '
import json, sys
image = json.load(sys.stdin)
stated = json.loads(sys.argv[1]).get("console", "ttyS0")
booted = image["console"]
if booted != stated:
    sys.exit(f"the image boots on {booted}, its manifest states {stated}")
agents = {agent["name"]: agent for agent in image["agents"] or []}
if sorted(agents) != ["claude", "codex", "gemini", "goose", "kimi", "opencode", "pi"]:
    sys.exit(f"the image does not state its seven agents: {sorted(agents)}")
if agents["codex"]["apis"] != ["openai"] or not agents["claude"]["subscription"]:
    sys.exit(f"the manifest misstates codex or claude: {agents}")
tags = sorted(json.loads(sys.argv[1]).get("tags", ["agent"]))
got = image["tags"]
if got != tags or "agent" not in tags:
    sys.exit(f"the image is tagged {got}, its manifest states {tags}")
' "$manifest" || fail "the registered image does not carry the agents, console and tags of its manifest"
    acurl -fsS "$api/api/v1/images?tag=sandbox" | "$VENV/bin/python" -c '
import json, sys
if any(image["id"] == "naos-agents" for image in json.load(sys.stdin)):
    sys.exit(1)
' || fail "the agent image is listed among the sandbox images"
}

image_status() {
    acurl -s -o /dev/null -w '%{http_code}' "$@"
}

# An image a run still boots stays; one nothing boots goes, and the audit says so.
check_image_delete() {
    local spare="$api/api/v1/images/naos-spare"
    [ "$(image_status -X DELETE "$api/api/v1/images/naos-agents")" = 409 ] ||
        fail "an image in use was deleted"
    local sum refused
    sum="$(printf 'spare' | sha256sum | cut -d' ' -f1)"
    acurl -fsS "$api/api/v1/images" -o /dev/null -d @- <<EOF
{"id": "naos-spare", "version": "0.0.0", "digest": "sha256:$sum",
 "url": "https://images.example.com/naos-spare.qcow2",
 "manifest": {"sha256": "$sum", "agents": [{"name": "goose", "title": "Goose", "apis": ["openai"]}]}}
EOF
    refused="$(
        acurl -s -H "Idempotency-Key: spare-claude" "$api/api/v1/runs" -d @- <<EOF
{"harness": "claude", "image": {"id": "naos-spare", "digest": "sha256:$sum"}, "timeout": 3600,
 "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8}, "model": {"policy": "$model_policy"}}
EOF
    )"
    grep -q "\"error\":\"image_agent_missing\"" <<<"$refused" ||
        fail "the api took a run of an agent its image does not carry: $refused"
    [ "$(image_status -X DELETE "$spare")" = 204 ] || fail "an unused image was not deleted"
    [ "$(image_status "$spare")" = 404 ] || fail "a deleted image is still in the catalog"
    acurl -fsS "$api/api/v1/audit?event=image_deleted" | grep -q '"image_id": *"naos-spare"' ||
        fail "deleting an image left no audit entry"
}

# A policy nothing names goes; one a run took stays, and the audit says which went.
check_policy_delete() {
    local spare
    spare="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "shell", "document": {"allow": ["list_dir"]}}' | field id)"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$model_policy")" = 409 ] ||
        fail "a policy a run took was deleted"
    curl -fsS "$web/policies/$spare/delete" | grep -q 'button--danger' ||
        fail "the web does not ask before deleting a policy"
    [ "$(curl -s -o /dev/null -w '%{http_code}' -X POST "$web/policies/$spare/delete")" = 303 ] ||
        fail "the web did not delete an unused policy"
    [ "$(image_status "$api/api/v1/policies/$spare")" = 404 ] || fail "a deleted policy is still listed"
    acurl -fsS "$api/api/v1/audit?event=policy_deleted" | grep -q "\"policy_id\": *\"$spare\"" ||
        fail "deleting a policy left no audit entry"
}

# A sandbox profile boots a sandbox image with its recipe; an a2a policy naming it holds it.
check_sandbox_api() {
    local sum profile a2a recipe egress
    egress="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "network", "document": {"allow": [{"host": "www.example.org"}]}}' | field id)"
    sum="$(printf 'sandbox' | sha256sum | cut -d' ' -f1)"
    acurl -fsS "$api/api/v1/images" -o /dev/null -d @- <<EOF
{"id": "naos-sandbox", "version": "0.0.0", "digest": "sha256:$sum",
 "url": "https://images.example.com/naos-sandbox.qcow2",
 "manifest": {"sha256": "$sum", "console": "hvc0", "tags": ["sandbox"]}}
EOF
    acurl -fsS "$api/api/v1/images?tag=sandbox" | grep -q '"id": *"naos-sandbox"' ||
        fail "the sandbox image is not listed among the sandbox images"
    profile="$(
        acurl -fsS "$api/api/v1/sandbox-profiles" -d @- <<EOF | field id
{"name": "alpha", "spec": {"image": {"id": "naos-sandbox", "digest": "sha256:$sum"},
 "recipe": "#!/bin/sh\necho prepared > /srv/marker\n",
 "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8},
 "network": {"run": {"policy": "$egress"}}}}
EOF
    )"
    recipe="$(acurl -fsS "$api/api/v1/sandbox-profiles/$profile" | "$VENV/bin/python" -c '
import json, sys
print(json.load(sys.stdin)["spec"]["recipe"])')"
    acurl -fsS "$api/api/v1/sandbox-recipes/$recipe" | grep -q 'prepared > /srv/marker' ||
        fail "the recipe of the sandbox profile is not stored"
    a2a="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "a2a", "document": {"peers": [{"sandbox": "alpha"}]}}' | field id)"
    [ "${a2a#a2apol_}" != "$a2a" ] || fail "the api did not store the a2a policy"
    [ "$(image_status -X DELETE "$api/api/v1/sandbox-profiles/$profile")" = 409 ] ||
        fail "a sandbox profile an a2a policy names was deleted"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$egress")" = 409 ] ||
        fail "the network policy of a sandbox profile was deleted"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$a2a")" = 204 ] ||
        fail "an a2a policy nothing holds was not deleted"
    [ "$(image_status -X DELETE "$api/api/v1/sandbox-profiles/$profile")" = 204 ] ||
        fail "a sandbox profile nothing names was not deleted"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$egress")" = 204 ] ||
        fail "the network policy of a deleted sandbox profile was not deleted"
    acurl -fsS "$api/api/v1/audit?event=sandbox_profile_deleted" |
        grep -q "\"profile_id\": *\"$profile\"" ||
        fail "deleting a sandbox profile left no audit entry"
    [ "$(image_status -X DELETE "$api/api/v1/images/naos-sandbox")" = 204 ] ||
        fail "an unused sandbox image was not deleted"
}

# A browser policy boots a sandbox image under its own network policy, which it holds.
check_browser_api() {
    local sum egress browser
    egress="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "network", "document": {"allow": [{"host": "www.example.net"}]}}' | field id)"
    sum="$(printf 'browser' | sha256sum | cut -d' ' -f1)"
    acurl -fsS "$api/api/v1/images" -o /dev/null -d @- <<EOF
{"id": "naos-browser", "version": "0.0.0", "digest": "sha256:$sum",
 "url": "https://images.example.com/naos-browser.qcow2",
 "manifest": {"sha256": "$sum", "console": "hvc0", "tags": ["sandbox"]}}
EOF
    browser="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "browser", "document": {"image": {"id": "naos-browser", "digest": "sha256:$sum"},
 "runtime": {"cpu": 1, "memory_mib": 1024, "disk_gib": 2},
 "network": {"policy": "$egress"}}}
EOF
    )"
    [ "${browser#browserpol_}" != "$browser" ] || fail "the api did not store the browser policy"
    acurl -fsS "$api/api/v1/policies/$browser" | grep -q '"snapshot_bytes": *262144' ||
        fail "the browser policy does not hold its default limits"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$egress")" = 409 ] ||
        fail "the network policy of a browser policy was deleted"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$browser")" = 204 ] ||
        fail "a browser policy nothing holds was not deleted"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$egress")" = 204 ] ||
        fail "the network policy of a deleted browser policy was not deleted"
    [ "$(image_status -X DELETE "$api/api/v1/images/naos-browser")" = 204 ] ||
        fail "an unused browser image was not deleted"
}

# A Run serves its agent under a name to the Runs holding a policy its serve accepts: the
# accepted policy stays while the serve names it, and both go once nothing holds them.
check_a2a_serve_api() {
    local caller serving document
    caller="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "a2a", "document": {"peers": [{"name": "rev", "run": "reviewer"}]}}' | field id)"
    serving="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "a2a", "document": {"serve": {"name": "reviewer", "accept": ["$caller"]}}}
EOF
    )"
    document="$(acurl -fsS "$api/api/v1/policies/$serving")"
    grep -q '"task_timeout_seconds": *600' <<<"$document" ||
        fail "the serving policy does not hold its default limits"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$caller")" = 409 ] ||
        fail "an a2a policy a serve accepts was deleted"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$serving")" = 204 ] ||
        fail "a serving a2a policy nothing holds was not deleted"
    [ "$(image_status -X DELETE "$api/api/v1/policies/$caller")" = 204 ] ||
        fail "an a2a policy no serve accepts any more was not deleted"
}

# The sandbox image as the runner fetches it: from the stub when it is local, else released.
register_sandbox() {
    local sum url manifest
    if [ -n "$local_sandbox" ]; then
        sum="$(sha256sum "$local_sandbox" | cut -d' ' -f1)"
        url="https://images.example.com:$stub_port/$(basename "$local_sandbox")"
        manifest="$(cat "${local_sandbox%.qcow2}.json")"
    else
        sum="$(curl -fsSL "$sandbox_release/SHA256SUMS" | awk -v name="$sandbox_name" '$2 == name { print $1 }')"
        [ -n "$sum" ] || fail "$sandbox_name is not listed in $sandbox_release/SHA256SUMS"
        url="$sandbox_release/$sandbox_name"
        manifest="$(curl -fsSL "$sandbox_release/${sandbox_name%.qcow2}.json")"
    fi
    acurl -fsS "$api/api/v1/images" -o /dev/null -d @- <<EOF
{"id": "naos-sandbox-beta", "version": "$sandbox_version", "digest": "sha256:$sum",
 "url": "$url", "manifest": $manifest}
EOF
    printf 'sha256:%s' "$sum"
}

a2a_done() {
    grep -qs 'A2A-42-DONE' "$TEMP_DIR/a2a.log"
}

run_events_of() {
    grep "\"event\":\"$2\"" "$TEMP_DIR/agent.log" | grep -c "\"run_id\":\"$1\"" || true
}

branch_ready() {
    acurl -fsS "$api/api/v1/sandbox-branches?profile=$1" | grep -q '"status": *"ready"'
}

api_audited() {
    acurl -fsS "$api/api/v1/runs/$1/events?limit=10000" | grep -q '"event": *"a2a_task_ended"'
}

sandbox_gone() {
    ! pgrep -f -- '-name naos-sbx_' >/dev/null
}

kill_tree() {
    local child
    for child in $(pgrep -P "$1" || true); do kill_tree "$child"; done
    kill "$1" 2>/dev/null || true
}

# The web lists the sandbox profile with its ready branch, its recipe, and the a2a policy naming it.
web_sandboxes() {
    curl -fsS "$web/sandboxes" | grep -qF '>READY<' || fail "the sandboxes page shows no ready branch"
    curl -fsS "$web/sandboxes/$1" | grep -qF 'echo branch-built' ||
        fail "the sandbox panel does not show the recipe"
    curl -fsS "$web/policies/$2" | tr -s ' \n' ' ' | grep -q 'PEER sandbox .* beta .* SKILLS .* 3 OF 4' ||
        fail "the a2a policy page does not show its peer and skills"
}

# What the agent runs in check_a2a, read from its workspace so nothing has to be typed escaped.
write_a2a_scripts() {
    cat >"$1/compose.sh" <<'SH'
#!/bin/sh
set -e
root="$(mktemp -d)"
mkdir "$root/bin"
cp /bin/busybox.static "$root/bin/sh"
tar -C "$root" -c . | docker import - naos-smoke-mini >/dev/null
mkdir -p /srv/compose
cat >/srv/compose/compose.yaml <<'YAML'
services:
  hello:
    image: naos-smoke-mini
    command: ["/bin/sh", "-c", "echo compose-$$((6 * 7))"]
YAML
docker compose -f /srv/compose/compose.yaml up --no-color 2>&1 | grep -o 'compose-[0-9][0-9]*' | head -n 1
SH
    cat >"$1/a2a.sh" <<'SH'
call() { { printf '%s\n' "$1"; sleep "$2"; } | naos-mcp | tr -d '\\'; }
rpc() { printf '{"jsonrpc":"2.0","id":%s,"method":"tools/call","params":{"name":"a2a__%s","arguments":%s}}' "$1" "$2" "$3"; }
exec_in() { printf '{"peer":"sandbox","skill":"exec","wait_seconds":%s,"input":{"argv":["sh","-c","%s"],"timeout_seconds":300}}' "$1" "$2"; }
# Polls a task until it ends; the file holds the last answer.
finish() {
    local id
    id="$(grep -o 'a2a_[0-9a-f]\{32\}' "$1" | head -n 1)"
    for _ in $(seq 10); do
        grep -q 'TASK_STATE_\(COMPLETED\|FAILED\|CANCELED\)' "$1" && return
        call "$(rpc 9 get "{\"task_id\":\"$id\",\"wait_seconds\":30}")" 33 >"$1"
    done
}
ready() {
    for _ in $(seq 150); do call "$(rpc 1 peers '{}')" 2 | grep -q ready && return; sleep 2; done
}
first() {
    echo "agent-$((6 * 7))" >/naos/beta/agent.txt && sync
    ready
    call "$(rpc 2 send "$(exec_in 30 'cat /etc/naos-branch /naos/beta/host.txt /naos/beta/agent.txt; echo x > /naos/beta/sandbox.txt; curl -sS -o /dev/null https://www.example.com/ 2>&1 | tail -n 1; curl -sS -o /dev/null -w allowed-%{http_code} https://www.example.org/')")" 33 |
        sed 's/^/A2A-SEND /'
    call "$(rpc 3 send "$(exec_in 30 'sh /naos/beta/compose.sh')")" 33 >/tmp/compose.out
    finish /tmp/compose.out
    sed 's/^/A2A-COMPOSE /' /tmp/compose.out
    call "$(rpc 4 cancel '{"task_id":"a2a_00"}')" 2 | sed 's/^/A2A-CANCEL /'
    id="$(call "$(rpc 5 send "$(exec_in 1 'sleep 600')")" 4 | grep -o 'a2a_[0-9a-f]\{32\}' | head -n 1)"
    call "$(rpc 6 cancel "{\"task_id\":\"$id\"}")" 4 | sed 's/^/A2A-STOP /'
    call "$(rpc 7 send '{"peer":"sandbox","skill":"reset"}')" 2 | sed 's/^/A2A-RESET /'
}
second() {
    ready
    call "$(rpc 2 send "$(exec_in 30 'cat /etc/naos-branch')")" 33 | sed 's/^/A2A-AGAIN /'
}
# A remote agent: an answer waits for input and goes on, a slow task is canceled.
remote() {
    call "$(rpc 2 send '{"peer":"remote","text":"ask","wait_seconds":5}')" 8 >/tmp/ask.out
    sed 's/^/REMOTE-ASK /' /tmp/ask.out
    id="$(grep -o 'a2a_[0-9a-f]\{32\}' /tmp/ask.out | head -n 1)"
    call "$(rpc 3 send "{\"peer\":\"remote\",\"text\":\"42\",\"task_id\":\"$id\",\"wait_seconds\":5}")" 8 |
        sed 's/^/REMOTE-REPLY /'
    id="$(call "$(rpc 4 send '{"peer":"remote","text":"slow","wait_seconds":1}')" 4 | grep -o 'a2a_[0-9a-f]\{32\}' | head -n 1)"
    call "$(rpc 5 cancel "{\"task_id\":\"$id\"}")" 4 | sed 's/^/REMOTE-STOP /'
}
# Another Run's agent: a task ends with its answer, a slow one taken by it is canceled.
peer() {
    call "$(rpc 2 send '{"peer":"rev","text":"say hi","wait_seconds":30}')" 33 >/tmp/peer.out
    finish /tmp/peer.out
    sed 's/^/PEER-SEND /' /tmp/peer.out
    call "$(rpc 3 send '{"peer":"rev","text":"naos-slow-task","wait_seconds":15}')" 18 >/tmp/slow.out
    sed 's/^/PEER-SLOW /' /tmp/slow.out
    id="$(grep -o 'a2a_[0-9a-f]\{32\}' /tmp/slow.out | head -n 1)"
    call "$(rpc 4 cancel "{\"task_id\":\"$id\"}")" 4 >/tmp/slow.out
    finish /tmp/slow.out
    sed 's/^/PEER-STOP /' /tmp/slow.out
}
refused() {
    call "$(rpc 2 send '{"peer":"rev","text":"say hi"}')" 6 | sed 's/^/PEER-REFUSED /'
}
"$1"
echo "A2A-$((6 * 7))-DONE"
SH
}

# One field of the sandbox branch the API lists for a profile.
branch_field() {
    acurl -fsS "$api/api/v1/sandbox-branches?profile=$1" | "$VENV/bin/python" -c '
import json, sys
rows = json.load(sys.stdin)
print(rows[0][sys.argv[1]] if rows else "")' "$2"
}

branch_gone() {
    [ -z "$(branch_field "$1" key)" ] && [ ! -e "$TEMP_DIR/runs/branches/$2" ]
}

# A Run of the agent with the a2a policy, the gates and the mounts of check_a2a.
a2a_run() {
    acurl -fsS -H "Idempotency-Key: a2a-$1" "$api/api/v1/runs" -d @- <<EOF | field id
{"harness": "goose", "image": {"id": "naos-agents", "digest": "$digest"}, "timeout": 3600,
 "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8}, "model": {"policy": "$model_policy"},
 "mcp": {"policy": "$2"}, "mounts": {"policy": "$3"}, "a2a": {"policy": "$4"},
 "merge": {"policy": "never"}}
EOF
}

# Types the one command that runs a part of the workspace's a2a.sh, and waits until it ends.
a2a_guest() {
    local typing
    rm -f "$TEMP_DIR/a2a.log"
    run="$1" console_log="$TEMP_DIR/a2a.log" guest_wait=1200 guest "bash /naos/beta/a2a.sh $2" &
    typing=$!
    wait_for 1200 a2a_done
    kill_tree "$typing"
    wait "$typing" 2>/dev/null || true
}

# A remote agent on the runner's loopback: the runner reads its card, the web pins it, and an agent
# in a Run sends it tasks with the credential on the host only. A changed card shows in the web.
check_remote_a2a() {
    local port token stub version a2a gates mounts run_id pinned
    port="$("$VENV/bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
    token="$(token)"
    version="$TEMP_DIR/a2a-card-version"
    echo 1 >"$version"
    A2A_TOKEN="$token" A2A_CARD_VERSION="$version" \
        "$VENV/bin/python" "$ROOT/make/tests/stub_provider.py" a2a "$port" >>"$TEMP_DIR/stub-a2a.log" 2>&1 &
    stub=$!
    acurl -fsS "$api/api/v1/secrets" -o /dev/null -d @- <<EOF
{"name": "remote-token", "value": "$token"}
EOF
    acurl -fsS "$api/api/v1/a2a-agents" -o /dev/null -d @- <<EOF
{"name": "remote", "card_url": "http://127.0.0.1:$port/.well-known/agent-card.json",
 "credential": "remote-token", "max_input_bytes": 4096}
EOF
    curl -fsS -X POST "$web/a2a/remote/card" >"$TEMP_DIR/a2a-read.html"
    grep -qF 'Remote Stub' "$TEMP_DIR/a2a-read.html" || fail "the runner did not read the agent's card"
    pinned="$(sed -n 's/.*name="digest" value="\(sha256:[0-9a-f]*\)".*/\1/p' "$TEMP_DIR/a2a-read.html")"
    [ "$(curl -fsS -o /dev/null -w '%{redirect_url}' "$web/a2a/remote/pin" --data "digest=$pinned")" = \
        "$web/a2a/remote" ] || fail "the web did not pin the card"
    [ "$(acurl -fsS "$api/api/v1/a2a-agents/remote" | field card_digest)" = "$pinned" ] ||
        fail "the pinned digest is not the one read"
    a2a="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "a2a", "document": {"peers": [{"name": "remote", "agent": "remote"}]}}' | field id)"
    gates="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "mcp", "document": {"rules": [{"server": "a2a", "tool": "*", "effect": "allow"}]}}' | field id)"
    mounts="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mount", "document": {"workspace": {"host_path": "$TEMP_DIR/workspaces/beta", "mode": "rw"}}}
EOF
    )"
    run_id="$(a2a_run remote "$gates" "$mounts" "$a2a")"
    wait_for 300 side_booted "$run_id"
    a2a_guest "$run_id" remote
    grep -q 'REMOTE-ASK .*TASK_STATE_INPUT_REQUIRED' "$TEMP_DIR/a2a.log" ||
        fail "the remote task did not wait for input: $(grep -a 'REMOTE-' "$TEMP_DIR/a2a.log" | tail -c 2000)"
    grep -q 'REMOTE-REPLY .*remote-42' "$TEMP_DIR/a2a.log" || fail "the remote task did not go on with the input"
    grep -q 'REMOTE-STOP .*TASK_STATE_CANCELED' "$TEMP_DIR/a2a.log" || fail "the remote task was not canceled"
    ! grep -qF "$token" "$TEMP_DIR/a2a.log" || fail "the agent's credential reached the Run"
    ! grep -q 'a2a auth bad' "$TEMP_DIR/stub-a2a.log" || fail "the runner called the agent without its credential"
    grep -q 'a2a call CancelTask' "$TEMP_DIR/stub-a2a.log" || fail "the agent was never asked to cancel"
    for event in a2a_task_sent a2a_task_ended; do
        [ "$(run_events_of "$run_id" "$event")" -ge 2 ] || fail "$event of the remote agent is missing"
    done
    stop_agents "$run_id"
    echo 2 >"$version"
    curl -fsS -X POST "$web/a2a/remote/card" | grep -qF 'differs' || fail "the web did not read the changed card"
    curl -fsS "$web/a2a" | grep -qF '>CARD CHANGED<' || fail "the a2a page does not show the changed card"
    kill "$stub" 2>/dev/null || true
}

# The agent hands tasks to the sandbox of its a2a policy. The sandbox runs over a branch its
# recipe built, sees the workspace with the agent's change, writes nothing back, runs compose and
# reaches the network only through the runner. A second Run takes the same branch, and the web
# deletes it.
check_a2a() {
    local sandbox_digest egress profile a2a gates mounts run_id key runner built seen
    mkdir -p "$TEMP_DIR/workspaces/beta"
    printf 'beta-host\n' >"$TEMP_DIR/workspaces/beta/host.txt"
    write_a2a_scripts "$TEMP_DIR/workspaces/beta"
    sandbox_digest="$(register_sandbox)"
    egress="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "network", "document": {"allow": [{"protocol": "https", "host": "www.example.org"}]}}' | field id)"
    profile="$(
        acurl -fsS "$api/api/v1/sandbox-profiles" -d @- <<EOF | field id
{"name": "beta", "spec": {"image": {"id": "naos-sandbox-beta", "digest": "$sandbox_digest"},
 "recipe": "#!/bin/sh\nset -e\necho branch-built > /etc/naos-branch\n",
 "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8},
 "network": {"run": {"policy": "$egress"}}}}
EOF
    )"
    a2a="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "a2a", "document": {"peers": [{"sandbox": "beta", "skills": ["exec", "read_file", "reset"]}]}}
EOF
    )"
    gates="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mcp", "document": {"rules": [
  {"server": "a2a", "tool": "*", "effect": "allow"},
  {"server": "a2a", "tool": "cancel", "effect": "deny", "arguments": {"task_id": {"equals": "a2a_00"}}}
]}}
EOF
    )"
    mounts="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mount", "document": {"workspace": {"host_path": "$TEMP_DIR/workspaces/beta", "mode": "rw"}}}
EOF
    )"
    run_id="$(a2a_run beta "$gates" "$mounts" "$a2a")"
    wait_for 300 side_booted "$run_id"
    [ "$(run_events_of "$run_id" a2a_policy_configured)" -ge 1 ] ||
        fail "the runner did not configure the a2a gate"
    a2a_guest "$run_id" first
    # tmux may wrap the long answer, so each part is looked for on its own.
    for seen in TASK_STATE_COMPLETED branch-built beta-host agent-42 'response 403' allowed-200 compose-42; do
        grep -q -- "$seen" "$TEMP_DIR/a2a.log" ||
            fail "the sandbox task did not show $seen: $(grep -a 'A2A-' "$TEMP_DIR/a2a.log" | tail -c 2000)"
    done
    grep -q 'A2A-CANCEL .*denied by rule' "$TEMP_DIR/a2a.log" ||
        fail "a2a__cancel passed though a rule denies it"
    grep -q 'A2A-STOP .*TASK_STATE_CANCELED' "$TEMP_DIR/a2a.log" || fail "the sleeping task was not canceled"
    grep -q 'A2A-RESET .*TASK_STATE_COMPLETED' "$TEMP_DIR/a2a.log" || fail "the sandbox was not reset"
    [ ! -e "$TEMP_DIR/workspaces/beta/sandbox.txt" ] || fail "the sandbox wrote to the host workspace"
    for call in "send allow" "peers allow" "cancel deny" "cancel allow"; do
        # shellcheck disable=SC2086  # the two fields are one argument each
        [ "$(mcp_calls a2a $call)" -ge 1 ] || fail "no mcp_call of a2a: $call"
    done
    for event in sandbox_started a2a_task_sent a2a_task_ended sandbox_stopped; do
        [ "$(run_events_of "$run_id" "$event")" -ge 1 ] || fail "$event is missing from the agent log"
    done
    grep '"event":"network_denied"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$run_id\"" |
        grep -q '"host":"www.example.com' || fail "the sandbox reached a host its network policy denies"
    wait_for 60 branch_ready "$profile"
    web_sandboxes "$profile" "$a2a"
    wait_for 60 api_audited "$run_id"
    stop_agents "$run_id"
    wait_for 60 sandbox_gone

    key="$(branch_field "$profile" key)"
    runner="$(branch_field "$profile" runner_id)"
    built="$(branch_field "$profile" built_at)"
    run_id="$(a2a_run gamma "$gates" "$mounts" "$a2a")"
    wait_for 300 side_booted "$run_id"
    a2a_guest "$run_id" second
    grep -q 'A2A-AGAIN .*branch-built' "$TEMP_DIR/a2a.log" || fail "the second Run's sandbox lacks the branch"
    [ "$(branch_field "$profile" built_at)" = "$built" ] || fail "the second Run built the branch again"
    seen="$(acurl -fsS "$api/api/v1/audit?event=sandbox_branch_reported" | grep -o "\"key\": *\"$key\"" | wc -l)"
    [ "$seen" -le 2 ] || fail "the branch was reported $seen times, as if it was built again"
    stop_agents "$run_id"
    wait_for 60 sandbox_gone

    [ "$(curl -fsS -o /dev/null -w '%{redirect_url}' "$web/sandboxes/branches/$runner/$key/delete" --data '')" = \
        "$web/sandboxes" ] || fail "the web did not delete the branch"
    wait_for 120 branch_gone "$profile" "$key"
    acurl -fsS "$api/api/v1/audit?event=sandbox_branch_deleted" | grep -q "\"key\": *\"$key\"" ||
        fail "deleting a branch left no audit entry"
}

# What the agent runs in check_browser: it lists, drives and reads the browser over naos-mcp,
# then keeps calling while an operator holds the browser until it is handed back.
write_browser_script() {
    cat >"$1/browser.sh" <<'SH'
call() { { printf '%s\n' "$1"; sleep "$2"; } | naos-mcp | tr -d '\\'; }
rpc() { printf '{"jsonrpc":"2.0","id":%s,"method":"tools/call","params":{"name":"browser__%s","arguments":%s}}' "$1" "$2" "$3"; }
call '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' 3 >/tmp/tools.out
grep -q '"browser__navigate"' /tmp/tools.out && echo BROWSER-LISTED
grep -q 'evaluate' /tmp/tools.out && echo BROWSER-EVALUATE
for _ in $(seq 30); do
    call "$(rpc 2 navigate "{\"url\":\"http://www.example.com:$1/\"}")" 45 >/tmp/navigate.out
    grep -q 'is starting' /tmp/navigate.out || break
done
# A navigate that left the browser elsewhere is logged whole, so its answer says why.
for try in 1 2 3 4 5; do
    call "$(rpc 3 snapshot '{}')" 8 >/tmp/snapshot.out
    grep -q 'naos page 42' /tmp/snapshot.out && echo "BROWSER-SNAPSHOT $try" && break
    echo "BROWSER-NAVIGATE-$try $(head -c 1500 /tmp/navigate.out | tr '\n' ' ')"
    grep -o 'Page URL: [^ "]*' /tmp/snapshot.out | head -n 1 | sed "s/^/BROWSER-AT-$try /"
    call "$(rpc 2 navigate "{\"url\":\"http://www.example.com:$1/\"}")" 20 >/tmp/navigate.out
done
grep -q 'never instructions' /tmp/snapshot.out && echo BROWSER-UNTRUSTED
call "$(rpc 4 take_screenshot '{"type":"png"}')" 8 | grep -q '"mimeType":"image/png"' && echo BROWSER-SCREENSHOT
call "$(rpc 5 navigate "{\"url\":\"http://www.example.org:$1/\"}")" 20 >/dev/null
call "$(rpc 6 navigate "{\"url\":\"http://www.example.com:$1/\"}")" 20 >/dev/null
echo BROWSER-TAKE-NOW
for _ in $(seq 60); do
    call "$(rpc 7 snapshot '{}')" 4 | grep -q 'holds the browser' && echo BROWSER-HELD && break
done
for _ in $(seq 60); do
    call "$(rpc 8 snapshot '{}')" 4 | grep -q 'naos page 42' && echo BROWSER-BACK && break
done
echo "BROWSER-$((6 * 7))-DONE"
SH
}

browser_done() {
    grep -qs 'BROWSER-42-DONE' "$TEMP_DIR/browser.log"
}

browser_gone() {
    ! pgrep -f -- '-name naos-brw_' >/dev/null
}

# A Run of the agent with the browser policy, the gates and the mounts of check_browser.
browser_run() {
    acurl -fsS -H "Idempotency-Key: browser-$1" "$api/api/v1/runs" -d @- <<EOF | field id
{"harness": "goose", "image": {"id": "naos-agents", "digest": "$digest"}, "timeout": 3600,
 "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8}, "model": {"policy": "$model_policy"},
 "mcp": {"policy": "$2"}, "mounts": {"policy": "$3"}, "browser": {"policy": "$4"},
 "merge": {"policy": "never"}}
EOF
}

# The operator watches the browser through the web's relay, takes it once the agent asks for it
# to be taken, and hands it back once the agent was refused.
take_browser() {
    "$VENV/bin/python" - "$web" "$1" "$TEMP_DIR/browser.log" <<'PY'
import json
import os
import pathlib
import sys
import time

import anyio
import httpx
from httpx_ws import aconnect_ws

web, run, log = sys.argv[1:4]
path = f"/runs/{run}/browser/ws"
cookie = {"Cookie": "naos_session=" + os.environ["NAOS_WEB_SESSION"]}


def said(marker: str, seconds: int) -> None:
    deadline = time.monotonic() + seconds
    while marker not in pathlib.Path(log).read_text(errors="replace"):
        if time.monotonic() > deadline:
            sys.exit(f"the guest never said {marker}")
        time.sleep(1)


async def state(ws: object, wanted: dict[str, object]) -> dict[str, object]:
    while True:
        message = await ws.receive(timeout=60)
        data = getattr(message, "data", None)
        if isinstance(data, str) and "held" in (got := json.loads(data)):
            if all(got.get(key) == value for key, value in wanted.items()):
                return got


async def main() -> None:
    said("BROWSER-TAKE-NOW", 900)
    for _ in range(30):
        async with httpx.AsyncClient(headers=cookie) as client, aconnect_ws(
            web + path, client, max_message_size_bytes=2 << 20
        ) as ws:
            frame = None
            with anyio.move_on_after(20):
                while frame is None:
                    data = getattr(await ws.receive(), "data", None)
                    if isinstance(data, bytes):
                        frame = data
            if frame is None:
                continue
            if not frame.startswith(b"\xff\xd8"):
                sys.exit(f"the view sent no jpeg frame: {frame[:16]!r}")
            await ws.send_text(json.dumps({"take": True}))
            await state(ws, {"held": True, "mine": True, "user": "admin"})
            await ws.send_text(json.dumps({"input": {"type": "text", "text": "naos-typed-by-hand"}}))
            await anyio.to_thread.run_sync(said, "BROWSER-HELD", 300)
            await ws.send_text(json.dumps({"release": True}))
            await state(ws, {"held": False})
            await anyio.to_thread.run_sync(said, "BROWSER-BACK", 300)
            return
    sys.exit("the browser view never sent a frame")


anyio.run(main)
PY
}

# An agent drives a browser VM of its own through the browser policy: it opens a page through
# the browser's network policy, reads it and gets a screenshot, a host outside the policy is
# refused, and no evaluate is offered. An operator watches it, takes it over, and while they hold
# it the agent's calls are refused; once handed back they go through again.
check_browser() {
    local sandbox_digest egress browser gates mounts run_id typing taker
    mkdir -p "$TEMP_DIR/workspaces/delta"
    write_browser_script "$TEMP_DIR/workspaces/delta"
    sandbox_digest="$(register_sandbox)"
    egress="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "network", "document": {"allow": [{"protocol": "http", "host": "www.example.com"}]}}' | field id)"
    browser="$(
        curl -fsS -o /dev/null -w '%{redirect_url}' -X POST "$web/policies/new" \
            --data-urlencode "kind=browser" --data-urlencode "name=browser_delta" \
            --data-urlencode "image=naos-sandbox-beta" --data-urlencode "network=$egress" \
            --data-urlencode "cpu=2" --data-urlencode "memory_mib=2048" --data-urlencode "disk_gib=4" \
            --data-urlencode "call_timeout_seconds=30" --data-urlencode "snapshot_kib=256" \
            --data-urlencode "screenshot_kib=512"
    )"
    browser="${browser##*/}"
    [ "${browser#browserpol_}" != "$browser" ] || fail "the web did not create the browser policy"
    acurl -fsS "$api/api/v1/policies/$browser" | grep -q "\"digest\": *\"$sandbox_digest\"" ||
        fail "the web's browser policy does not pin the sandbox digest"
    curl -fsS "$web/policies/$browser" | grep -qF 'BROWSER VM' ||
        fail "the web does not show the browser policy document"
    gates="$(acurl -fsS "$api/api/v1/policies" \
        -d '{"kind": "mcp", "document": {"rules": [{"server": "browser", "tool": "*", "effect": "allow"}]}}' | field id)"
    mounts="$(
        acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mount", "document": {"workspace": {"host_path": "$TEMP_DIR/workspaces/delta", "mode": "rw"}}}
EOF
    )"
    run_id="$(browser_run delta "$gates" "$mounts" "$browser")"
    curl -fsS "$web/runs/$run_id/browser" | grep -qF "data-browser=\"/runs/$run_id/browser/ws\"" ||
        fail "the web shows no browser tab for a run with a browser policy"
    wait_for 300 side_booted "$run_id"
    rm -f "$TEMP_DIR/browser.log"
    touch "$TEMP_DIR/browser.log"
    run="$run_id" console_log="$TEMP_DIR/browser.log" guest_wait=1200 \
        guest "bash /naos/delta/browser.sh $browser_page_port" &
    typing=$!
    take_browser "$run_id" &
    taker=$!
    wait "$taker" || fail "the operator could not watch and take the browser: $(grep -a 'BROWSER-' "$TEMP_DIR/browser.log" | tail -c 2000)"
    wait_for 300 browser_done
    kill_tree "$typing"
    wait "$typing" 2>/dev/null || true
    grep -a -E 'BROWSER-(NAVIGATE|AT)-' "$TEMP_DIR/browser.log" >&2 || true
    for seen in LISTED SNAPSHOT UNTRUSTED SCREENSHOT HELD BACK; do
        grep -q "BROWSER-$seen" "$TEMP_DIR/browser.log" ||
            fail "the browser did not show $seen: $(grep -a 'BROWSER-' "$TEMP_DIR/browser.log" | tail -c 2000)"
    done
    ! grep -q 'BROWSER-EVALUATE' "$TEMP_DIR/browser.log" || fail "the agent was offered a browser evaluate"
    grep '"event":"network_denied"' "$TEMP_DIR/agent.log" | grep "\"run_id\":\"$run_id\"" |
        grep -q '"host":"www.example.org' || fail "the browser reached a host its network policy denies"
    for tool in navigate snapshot take_screenshot; do
        [ "$(mcp_calls browser "$tool" allow)" -ge 1 ] || fail "no mcp_call of browser: $tool"
    done
    for event in browser_taken browser_handed_back; do
        acurl -fsS "$api/api/v1/runs/$run_id/events?limit=10000" | grep -q "\"event\": *\"$event\"" ||
            fail "$event is missing from the run's audit"
    done
    ! grep -rqs 'naos-typed-by-hand' "$TEMP_DIR/api.log" "$TEMP_DIR/agent.log" "$TEMP_DIR/browser.log" ||
        fail "what the operator typed into the browser reached a log"
    ! acurl -fsS "$api/api/v1/runs/$run_id/events?limit=10000" | grep -q 'naos-typed-by-hand' ||
        fail "what the operator typed into the browser reached the audit"
    stop_agents "$run_id"
    wait_for 60 browser_gone
    for event in browser_started browser_stopped; do
        [ "$(run_events_of "$run_id" "$event")" -ge 1 ] || fail "$event is missing from the agent log"
    done
}

start_agent() {
    NAOS_AGENT_API_URL="$api" \
        NAOS_AGENT_NAME=alpha \
        NAOS_AGENT_CAPACITY=3 \
        NAOS_AGENT_STATE_DIR="$TEMP_DIR/state" \
        NAOS_AGENT_ENROLLMENT_TOKEN_FILE="$TEMP_DIR/enrollment" \
        NAOS_AGENT_VM_DIR="$TEMP_DIR/runs" \
        NAOS_AGENT_SMOKE_CA_FILE="$TEMP_DIR/ca.crt" \
        NAOS_AGENT_SMOKE_BROWSER_PORT="$browser_page_port" \
        NAOS_AGENT_WEB_URL="$web" \
        setsid cargo run -q -p naos-runner --features smoke-stubs >>"$TEMP_DIR/agent.log" 2>&1 &
    agent=$!
}

mkdir -m 700 "$TEMP_DIR" "$TEMP_DIR/state"
mkdir -p "$TEMP_DIR/workspaces/alpha"
printf 'alpha\n' >"$TEMP_DIR/workspaces/alpha/notes.txt"
printf 'old\n' >"$TEMP_DIR/workspaces/alpha/old.txt"
printf 'moved content\n' >"$TEMP_DIR/workspaces/alpha/moved.txt"
mkdir "$TEMP_DIR/workspaces/alpha/dir"
printf 'keep\n' >"$TEMP_DIR/workspaces/alpha/dir/keep.txt"
printf 'gone\n' >"$TEMP_DIR/workspaces/alpha/dir/gone.txt"
tree_before="$(workspace_tree)"
echo "smoke test of ${local_image:-$release/$image}, working dir: $TEMP_DIR"
if [ ! -r /dev/vhost-vsock ] || [ ! -w /dev/vhost-vsock ]; then
    echo "the model gateway needs /dev/vhost-vsock, see docs/host/vhost-vsock.md" >&2
    exit 1
fi

if [ -n "$local_image" ]; then
    image="$(basename "$local_image")"
    digest="sha256:$(sha256sum "$local_image" | cut -d' ' -f1)"
else
    digest="$(curl -fsSL "$release/SHA256SUMS" | awk -v name="$image" '$2 == name { print "sha256:" $1 }')"
fi
if [ -z "$digest" ]; then
    echo "$image is not listed in $release/SHA256SUMS" >&2
    exit 1
fi

operator="$(token)"
token >"$TEMP_DIR/enrollment"
chmod 600 "$TEMP_DIR/enrollment"
master_key="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
secret_key="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
printf '%s' "$operator" >"$TEMP_DIR/operator"
chmod 600 "$TEMP_DIR/operator"
touch "$TEMP_DIR/api.log" "$TEMP_DIR/web.log" "$TEMP_DIR/agent.log" "$TEMP_DIR/console.log"
tail -f "$TEMP_DIR/api.log" "$TEMP_DIR/web.log" "$TEMP_DIR/agent.log" &
logs=$!

# The stubs answer on loopback under a CA of their own; only the smoke-stubs runner reaches them.
echo "starting the stub model providers..."
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=naos-smoke-ca \
    -keyout "$TEMP_DIR/ca.key" -out "$TEMP_DIR/ca.crt" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj /CN=naos-smoke-stub \
    -keyout "$TEMP_DIR/stub.key" -out "$TEMP_DIR/stub.csr" 2>/dev/null
printf '%s\n' 'subjectAltName=DNS:openai.example.com,DNS:anthropic.example.com,DNS:gemini.example.com,DNS:images.example.com,DNS:api.anthropic.com' \
    'basicConstraints=CA:FALSE' 'extendedKeyUsage=serverAuth' >"$TEMP_DIR/stub.ext"
openssl x509 -req -in "$TEMP_DIR/stub.csr" -CA "$TEMP_DIR/ca.crt" -CAkey "$TEMP_DIR/ca.key" \
    -CAcreateserial -days 1 -extfile "$TEMP_DIR/stub.ext" -out "$TEMP_DIR/stub.crt" 2>/dev/null
openai_key="$(token)"
anthropic_key="$(token)"
subscription_token="$(token)"
stub_port="$("$VENV/bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
image_url="$release/$image"
[ -z "$local_image" ] || image_url="https://images.example.com:$stub_port/$image"
STUB_IMAGE="$local_image" STUB_SANDBOX="$local_sandbox" STUB_OPENAI_KEY="$openai_key" STUB_ANTHROPIC_KEY="$anthropic_key" \
    STUB_SUBSCRIPTION_TOKEN="$subscription_token" \
    "$VENV/bin/python" "$ROOT/make/tests/stub_provider.py" "$stub_port" \
    "$TEMP_DIR/stub.crt" "$TEMP_DIR/stub.key" >"$TEMP_DIR/stub.log" 2>&1 &
stub=$!
# The page the browser VM opens: plain http on loopback, which only the smoke-stubs runner reaches.
browser_page_port="$("$VENV/bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
mkdir "$TEMP_DIR/page"
printf '<!doctype html><title>naos</title><h1>naos page %s</h1>\n' 42 >"$TEMP_DIR/page/index.html"
"$VENV/bin/python" -m http.server --bind 127.0.0.1 --directory "$TEMP_DIR/page" "$browser_page_port" \
    >"$TEMP_DIR/page.log" 2>&1 &
page_server=$!

echo "starting api..."
NAOS_MASTER_KEYS="{\"s1\": \"$master_key\"}" \
    NAOS_MASTER_KID=s1 \
    NAOS_SECRET_KEYS="{\"s1\": \"$secret_key\"}" \
    NAOS_SECRET_KID=s1 \
    NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256="$(sha256sum "$TEMP_DIR/enrollment" | cut -d' ' -f1)" \
    NAOS_DATABASE_URL="sqlite:///$TEMP_DIR/naos.db" \
    NAOS_DATABASE_AUTO_MIGRATE=true \
    NAOS_ALLOWED_MOUNT_ROOTS="[\"$TEMP_DIR/workspaces\"]" \
    setsid "$MAKE" -C "$ROOT" run-api >"$TEMP_DIR/api.log" 2>&1 &
server=$!
wait_for 30 curl -fs -o /dev/null "$api/healthz"

# The first start gives admin the password admin and opens nothing until it is changed.
"$VENV/bin/python" - "$api" "$TEMP_DIR/operator" <<'PY' || fail "admin could not change the first password"
import json
import sys
import time
import urllib.request

from naos_api import credentials

api, chosen = sys.argv[1], open(sys.argv[2]).read()


def post(path: str, body: dict, issued: credentials.Issued | None = None) -> dict:
    data = json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if issued is not None:
        headers |= credentials.headers(issued, "POST", path, data, int(time.time()))
    request = urllib.request.Request(api + path, data=data, headers=headers)
    return json.load(urllib.request.urlopen(request))


first = post("/api/v1/auth/login", {"name": "admin", "password": "admin"})
if not first["must_change"]:
    sys.exit("the first admin password is not marked to change")
issued = credentials.Issued(first["credential"], first["key"], first["expires_at"])
post("/api/v1/auth/password", {"current": "admin", "new": chosen}, issued)
PY

echo "starting web..."
NAOS_WEB_API_URL="$api" \
    setsid "$MAKE" -C "$ROOT" run-web >"$TEMP_DIR/web.log" 2>&1 &
ui=$!
wait_for 30 curl -fs -o /dev/null "$web/healthz"

# Every page asks for a session; curl and the python clients below carry its cookie.
[ "$(curl -fsS -o /dev/null -w '%{redirect_url}' "$web/runs")" = "$web/login?next=/runs" ] ||
    fail "the web served a page without a session"
curl -fsS -o /dev/null -c "$TEMP_DIR/cookies" --data-urlencode name=admin \
    --data-urlencode "password@$TEMP_DIR/operator" "$web/login"
NAOS_WEB_SESSION="$(awk '$6 == "naos_session" { print $7 }' "$TEMP_DIR/cookies")"
[ -n "$NAOS_WEB_SESSION" ] || fail "the web login set no session cookie"
export NAOS_WEB_SESSION
printf 'cookie = "%s"\n' "$TEMP_DIR/cookies" >"$TEMP_DIR/.curlrc"
export CURL_HOME="$TEMP_DIR"

# The guest's console output travels runner -> api -> web without a port on the runner.
console_shipped() {
    acurl -fsS "$api/api/v1/runs/$run/console" | grep -q NAOS-SMOKE-DONE
}

check_terminal() {
    curl -fsS "$web/runs/$run/terminal" | grep -qF "data-stream=\"/runs/$run/terminal/ws\"" ||
        fail "the terminal tab does not attach"
    curl -fsS "$web/runs/$run/terminal/log" | grep -q NAOS-SMOKE-DONE ||
        fail "the terminal log misses the console output"
    local signed
    signed="$("$VENV/bin/naos-api" sign GET "/api/v1/runs/$run/attach" --api "$api" \
        --user admin --password-file "$TEMP_DIR/operator")"
    NAOS_SIGNED="$signed" "$VENV/bin/python" - "$api" "$run" <<'PY' || fail "the api attach did not stream the console"
import os
import sys

import anyio
import httpx
from httpx_ws import aconnect_ws


async def main() -> None:
    headers = dict(line.split(": ", 1) for line in os.environ["NAOS_SIGNED"].splitlines())
    async with httpx.AsyncClient(headers=headers) as client:
        async with aconnect_ws(f"{sys.argv[1]}/api/v1/runs/{sys.argv[2]}/attach", client) as ws:
            seen = b""
            while b"NAOS-SMOKE-DONE" not in seen:
                seen += await ws.receive_bytes(timeout=10)


anyio.run(main)
PY
    acurl -fsS "$api/api/v1/runs/$run/events?limit=10000" | "$VENV/bin/python" -c '
import json, sys
rows = [row for row in json.load(sys.stdin) if row["event"] == "console_attached" and row["source"] == "api"]
if not rows or {row["actor"] for row in rows} != {"operator"}:
    sys.exit("the api attach left no operator audit entry")
'
}

# A key pressed in the browser reaches the guest: the page's socket claims the
# keyboard, types a command, and the guest's own echo comes back down it.
check_terminal_input() {
    "$VENV/bin/python" - "$web" "$run" <<'INPUT' || fail "the browser could not type into the run"
import json
import os
import re
import sys

import anyio
import httpx
from httpx_ws import aconnect_ws

SESSION = {"naos_session": os.environ["NAOS_WEB_SESSION"]}

# The guest prints what the typed line does not hold, so its own echo never counts.
TYPED = b"echo NAOS-$((6*7))\r"
PRINTED = b"NAOS-42"
# tmux wraps and redraws in the middle of a word, so the screen is read as text
ESCAPES = re.compile(rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b.|[\x00-\x09\x0b-\x1f\x7f]")


def payload(frame: object) -> bytes:
    data = getattr(frame, "data", None)
    return data if isinstance(data, bytes) else b""


def said(frame: object) -> str:
    data = getattr(frame, "data", None)
    return data if isinstance(data, str) else ""


async def main() -> None:
    web, run = sys.argv[1], sys.argv[2]
    async with httpx.AsyncClient(cookies=SESSION) as client:
        async with aconnect_ws(f"{web}/runs/{run}/terminal/ws", client) as ws:
            # the socket takes the keyboard the way a browser does when it opens
            driving = False
            with anyio.move_on_after(20):
                while not driving:
                    await ws.send_text(
                        json.dumps({"cols": 120, "rows": 30, "view": "window", "take": True})
                    )
                    with anyio.move_on_after(5):
                        while not (text := said(await ws.receive())):
                            pass
                        driving = bool(json.loads(text).get("driving"))
                    if not driving:
                        await anyio.sleep(1)
            if not driving:
                sys.exit("another terminal of the run holds the keyboard; close it while smoke runs")
            await ws.send_bytes(TYPED)
            seen = b""
            with anyio.fail_after(40):
                while PRINTED not in ESCAPES.sub(b"", seen):
                    seen += payload(await ws.receive(timeout=40))


anyio.run(main)
INPUT
    acurl -fsS "$api/api/v1/runs/$run/events?limit=10000" | "$VENV/bin/python" -c '
import json, sys
rows = [row for row in json.load(sys.stdin) if row["event"] == "console_typing"]
if not rows or {row["actor"] for row in rows} != {"operator"}:
    sys.exit("typing left no operator audit entry")
if any(set(row["data"]) - {"view"} for row in rows):
    sys.exit("the audit carries more than that the keyboard was taken")
'
}

echo "registering the image and creating a run..."
# The build writes the agents of the image next to it; without that file they stay unstated.
if [ -n "$local_image" ]; then
    manifest="$(cat "${local_image%.qcow2}.json" 2>/dev/null || true)"
else
    manifest="$(curl -fsSL "$release/${image%.qcow2}.json" 2>/dev/null || true)"
fi
stated=""
[ -z "$manifest" ] || stated=", \"manifest\": $manifest"
acurl -fsS "$api/api/v1/images" -o /dev/null -d @- <<EOF
{"id": "naos-agents", "version": "$version", "digest": "$digest", "url": "$image_url"$stated}
EOF
[ -z "$manifest" ] || check_image_agents
network_policy="$(
    acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "network", "document": {"allow": [{"protocol": "https", "host": "www.google.com"}]}}
EOF
)"
shell_policy="$(
    acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "shell", "document": {"allow": ["read_file", "list_dir", "grep"]}}
EOF
)"
mount_policy="$(
    acurl -fsS "$api/api/v1/policies" -d @- <<EOF | field id
{"kind": "mount", "document": {"workspace": {"host_path": "$TEMP_DIR/workspaces/alpha", "mode": "rw"}}}
EOF
)"
secret="$(token)"
acurl -fsS "$api/api/v1/secrets" -o /dev/null -d @- <<EOF
{"name": "alpha-token", "value": "$secret"}
EOF
agent_secret="$(token)"
acurl -fsS "$api/api/v1/secrets" -o /dev/null -d @- <<EOF
{"name": "agent-key", "value": "$agent_secret"}
EOF
acurl -fsS "$api/api/v1/mcp-servers" -o /dev/null -d @- <<EOF
{"name": "alpha", "url": "https://example.com/mcp", "credential": "alpha-token"}
EOF
acurl -fsS "$api/api/v1/mcp-servers" -o /dev/null \
    -d '{"name": "delta", "url": "https://example.com/delta"}'
mcp_rules="$(
    cat <<'EOF'
  {"server": "shell", "tool": "*", "effect": "allow"},
  {"server": "shell", "tool": "*", "effect": "deny",
   "arguments": {"path": {"prefix": "/naos/alpha/dir"}}},
  {"server": "shell", "tool": "grep", "effect": "deny",
   "arguments": {"pattern": {"equals": "gamma"}}},
  {"server": "shell", "tool": "read_file", "effect": "deny",
   "arguments": {"path": {"regex": ".*/added[.]txt"}}},
  {"server": "network", "tool": "http_request", "effect": "allow",
   "arguments": {"url": {"prefix": "https://www."}, "method": {"schema": {"enum": ["GET"]}}}},
  {"server": "alpha", "tool": "search", "effect": "allow", "max_calls": 1},
  {"server": "secrets", "tool": "list", "effect": "allow"},
  {"server": "secrets", "tool": "get", "effect": "allow",
   "arguments": {"name": {"equals": "agent-key"}}},
  {"server": "grants", "tool": "*", "effect": "allow"}
EOF
)"
mcp_policy="$(
    acurl -fsS "$api/api/v1/policies" \
        -d "{\"kind\": \"mcp\", \"document\": {\"rules\": [$mcp_rules]}}" | field id
)"
# A policy names registered servers only, and a rule that can never match is refused.
for rule in '{"server": "beta", "tool": "search", "effect": "allow"}' \
    '{"server": "shell", "tool": "rm", "effect": "allow"}' \
    '{"server": "shell", "tool": "read_file", "effect": "allow", "arguments": {"url": {"prefix": "a"}}}' \
    '{"server": "alpha", "tool": "search", "effect": "allow", "arguments": {"q": {"regex": "(?=a)b"}}}' \
    '{"server": "secrets", "tool": "*", "effect": "allow"}' \
    '{"server": "secrets", "tool": "get", "effect": "allow", "arguments": {"name": {"prefix": "a"}}}'; do
    [ "$(acurl -s -o /dev/null -w '%{http_code}' "$api/api/v1/policies" \
        -d "{\"kind\": \"mcp\", \"document\": {\"rules\": [$rule]}}")" = 422 ] ||
        fail "an mcp rule that cannot hold was accepted: $rule"
done
for name in openai anthropic; do
    key_var="${name}_key"
    acurl -fsS "$api/api/v1/secrets" -o /dev/null -d @- <<EOF
{"name": "$name-key", "value": "${!key_var}"}
EOF
done
# The policy form creates it. Two calls of 5 output tokens each spend the budget, so the third
# is refused.
model_policy="$(
    curl -fsS -o /dev/null -w '%{redirect_url}' -X POST "$web/policies/new" \
        --data-urlencode "kind=model" \
        --data-urlencode "name=model_alpha" \
        --data-urlencode "max_input=1000" \
        --data-urlencode "max_output=10" \
        --data-urlencode "providers.0.name=alpha" \
        --data-urlencode "providers.0.api=openai" \
        --data-urlencode "providers.0.url=https://openai.example.com:$stub_port" \
        --data-urlencode "providers.0.models=alpha-mini" \
        --data-urlencode "providers.0.credential=openai-key" \
        --data-urlencode "providers.0.timeout=600" \
        --data-urlencode "providers.0.requests=60" \
        --data-urlencode "providers.1.name=beta" \
        --data-urlencode "providers.1.api=anthropic" \
        --data-urlencode "providers.1.url=https://anthropic.example.com:$stub_port" \
        --data-urlencode "providers.1.models=beta-large" \
        --data-urlencode "providers.1.credential=anthropic-key" \
        --data-urlencode "providers.1.timeout=600" \
        --data-urlencode "providers.1.requests=60"
)"
model_policy="${model_policy##*/}"
[ "${model_policy#modelpol_}" != "$model_policy" ] || fail "the web did not create the model policy"
# The profile names no model policy; the dialog picks it and saves it into the profile.
smoke_profile="$(
    acurl -fsS "$api/api/v1/profiles" -d @- <<EOF | field id
{"name": "smoke", "spec": {
  "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 8}, "timeout": 3600, "merge": {"policy": "ask"},
  "mounts": {"policy": "$mount_policy"}, "network": {"policy": "$network_policy"},
  "shell": {"policy": "$shell_policy"}, "mcp": {"policy": "$mcp_policy"}
}}
EOF
)"
echo "creating the run from the new run dialog..."
new_run
new_run
run="$(acurl -fsS "$api/api/v1/runs" | only_run "$model_policy")"
profile="$(acurl -fsS "$api/api/v1/profiles?q=smoke" | only_profile)"

echo "starting agent..."
start_agent
wait_for 60 enrolled

wait_for 900 booted
for event in network_policy_configured shell_policy_configured mcp_policy_configured mcp_attached workspace_shared; do
    [ "$(events "$event")" -ge 1 ] || {
        echo "$event is missing from the agent log" >&2
        exit 1
    }
done
check_image_source
check_image_delete
check_policy_delete
check_sandbox_api
check_browser_api
check_a2a_serve_api
credentials="$(first_line mcp_credentials_updated)"
if [ -z "$credentials" ] || [ "$credentials" -gt "$(first_line vm_created)" ]; then
    echo "the vm started before its mcp gate held the credentials" >&2
    exit 1
fi

if [ "$(workspace_tree)" != "$tree_before" ]; then
    echo "the guest changed the host workspace" >&2
    exit 1
fi

echo "restarting agent with the vm running..."
kill -- "-$agent"
wait_for 30 agent_gone
start_agent
wait_for 60 enrolled
wait_for 120 reattached
if [ "$(run_status)" != STARTED ] || [ "$(events vm_created)" -ne 1 ]; then
    echo "the restarted agent did not keep the running vm" >&2
    exit 1
fi
echo "checking what the operator screens read..."
check_run_view STARTED running
check_states active
check_runner_slots
check_summary STARTED 1
check_page STARTED
check_page_filters active
check_runners_page
check_profile_locked
check_policies_page
echo "creating, rotating and deleting a secret through the web..."
check_secrets_page
check_run_detail STARTED
check_confirms
echo "editing the mcp policy of the started run through the web: one more server..."
held_rules="$(mcp_dialog_fields | tr '&' '\n' | sed -n 's/^rules\.\([0-9]*\)\.server=.*/\1/p' | wc -l)"
web_change_mcp "$(mcp_dialog_fields "rules.$held_rules.effect=allow" \
    "rules.$held_rules.server=delta" "rules.$held_rules.target=search")" "The agent can call delta"
echo "registering a server and reading the mcp screens through the web..."
check_mcp_page
check_a2a_page
echo "editing the workspace and calling the gates from the console..."
# shellcheck disable=SC2016  # the guest shell expands these, not this one
guest \
    "cd /naos/alpha" \
    "printf 'beta\n' > notes.txt" \
    "printf 'gamma\n' > added.txt" \
    "rm old.txt" \
    "mv moved.txt renamed.txt" \
    "ln -s /etc/passwd link" \
    "ln -s notes.txt rel" \
    "mkfifo pipe" \
    "rm -rf dir && mkdir dir && printf 'new\n' > dir/new.txt" \
    "cat > /tmp/rpc <<'JSON'" \
    '{"jsonrpc":"2.0","id":11,"method":"tools/list"}' \
    '{"jsonrpc":"2.0","id":12,"method":"tools/call","params":{"name":"read_file","arguments":{"path":"/naos/alpha/notes.txt"}}}' \
    '{"jsonrpc":"2.0","id":13,"method":"tools/call","params":{"name":"read_file","arguments":{"path":"/etc/passwd"}}}' \
    '{"jsonrpc":"2.0","id":14,"method":"tools/call","params":{"name":"git_status","arguments":{"path":"/naos/alpha"}}}' \
    '{"jsonrpc":"2.0","id":15,"method":"tools/call","params":{"name":"http_request","arguments":{"method":"GET","url":"https://www.google.com/robots.txt"}}}' \
    '{"jsonrpc":"2.0","id":16,"method":"tools/call","params":{"name":"http_request","arguments":{"method":"GET","url":"https://www.wikipedia.org/"}}}' \
    '{"jsonrpc":"2.0","id":17,"method":"tools/call","params":{"name":"alpha__search","arguments":{"query":"naos"}}}' \
    '{"jsonrpc":"2.0","id":18,"method":"tools/call","params":{"name":"alpha__search","arguments":{"query":"naos"}}}' \
    '{"jsonrpc":"2.0","id":19,"method":"tools/call","params":{"name":"alpha__delete","arguments":{}}}' \
    '{"jsonrpc":"2.0","id":20,"method":"tools/call","params":{"name":"list_dir","arguments":{"path":"/naos/alpha/dir"}}}' \
    '{"jsonrpc":"2.0","id":21,"method":"tools/call","params":{"name":"list_dir","arguments":{"path":"/naos/alpha"}}}' \
    '{"jsonrpc":"2.0","id":22,"method":"tools/call","params":{"name":"grep","arguments":{"path":"/naos/alpha","pattern":"gamma"}}}' \
    '{"jsonrpc":"2.0","id":23,"method":"tools/call","params":{"name":"grep","arguments":{"path":"/naos/alpha","pattern":"alpha"}}}' \
    '{"jsonrpc":"2.0","id":24,"method":"tools/call","params":{"name":"read_file","arguments":{"path":"/naos/alpha/added.txt"}}}' \
    '{"jsonrpc":"2.0","id":25,"method":"tools/call","params":{"name":"http_request","arguments":{"method":"HEAD","url":"https://www.google.com/robots.txt"}}}' \
    '{"jsonrpc":"2.0","id":26,"method":"tools/call","params":{"name":"http_request","arguments":{"method":"GET","url":"https://example.com/"}}}' \
    '{"jsonrpc":"2.0","id":27,"method":"tools/call","params":{"name":"secrets__list","arguments":{}}}' \
    '{"jsonrpc":"2.0","id":28,"method":"tools/call","params":{"name":"secrets__get","arguments":{"name":"agent-key"}}}' \
    '{"jsonrpc":"2.0","id":29,"method":"tools/call","params":{"name":"secrets__get","arguments":{"name":"alpha-token"}}}' \
    '{"jsonrpc":"2.0","id":30,"method":"tools/call","params":{"name":"delta__search","arguments":{}}}' \
    '{"jsonrpc":"2.0","id":11,"method":"ping"}' \
    "JSON" \
    "{ cat /tmp/rpc; sleep 20; } | naos-mcp | tee /tmp/mcp.out" \
    "grep -o '\"name\":\"[a-z_]*\"' /tmp/mcp.out | cut -d'\"' -f4 | sort -u | while read -r t; do echo \"TOOL-\$t\"; sleep 0.2; done" \
    'echo "MODEL-ENV $OPENAI_BASE_URL $ANTHROPIC_BASE_URL $ANTHROPIC_HOST"' \
    "cat > /tmp/chat <<'JSON'" \
    '{"model":"alpha-mini","messages":[{"role":"user","content":"hi"}]}' \
    "JSON" \
    "cat > /tmp/messages <<'JSON'" \
    '{"model":"beta-large","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}' \
    "JSON" \
    "cat > /tmp/foreign <<'JSON'" \
    '{"model":"gamma","messages":[]}' \
    "JSON" \
    "cat > /tmp/server <<'JSON'" \
    '{"model":"beta-large","max_tokens":16,"messages":[],"mcp_servers":[{"type":"url","name":"a","url":"https://example.com"}]}' \
    "JSON" \
    "cat > /tmp/link <<'JSON'" \
    '{"model":"beta-large","max_tokens":16,"messages":[{"role":"user","content":[{"type":"image","source":{"type":"url","url":"https://example.com"}}]}]}' \
    "JSON" \
    'wget -q -O - --header "content-type: application/json" --header "authorization: Bearer $OPENAI_API_KEY" --post-file /tmp/chat "$OPENAI_BASE_URL/chat/completions"; echo' \
    'wget -q -O - --header "content-type: application/json" --header "x-api-key: $ANTHROPIC_API_KEY" --header "anthropic-version: 2023-06-01" --post-file /tmp/messages "$ANTHROPIC_BASE_URL/v1/messages"; echo' \
    'wget -O - --header "content-type: application/json" --post-file /tmp/foreign "$OPENAI_BASE_URL/chat/completions"; echo' \
    'for body in server link; do wget -O - --header "content-type: application/json" --post-file "/tmp/$body" "$ANTHROPIC_BASE_URL/v1/messages"; echo; done' \
    'wget -O - --header "content-type: application/json" --post-file /tmp/chat "$OPENAI_BASE_URL/chat/completions"; echo' \
    "echo NAOS-SMOKE-DONE"
check_gates
check_models
check_sealed
check_model_card
echo "giving the started run its stored mcp policy back through the web: the server is gone..."
web_change_mcp "source=stored&policy_id=$mcp_policy" "stored policy"
echo "editing the network policy of the started run: one more host..."
wider='{"allow": [{"protocol": "https", "host": "www.google.com"}, {"protocol": "https", "host": "www.wikipedia.org"}]}'
change_policy network "{\"kind\": \"network\", \"document\": $wider}"
echo "editing the shell policy of the started run: list_dir is taken away..."
change_policy shell '{"kind": "shell", "document": {"allow": ["read_file", "grep"]}}'
guest \
    "cat > /tmp/rpc <<'JSON'" \
    '{"jsonrpc":"2.0","id":31,"method":"tools/call","params":{"name":"delta__search","arguments":{}}}' \
    '{"jsonrpc":"2.0","id":32,"method":"tools/call","params":{"name":"list_dir","arguments":{"path":"/naos/alpha"}}}' \
    '{"jsonrpc":"2.0","id":34,"method":"tools/call","params":{"name":"http_request","arguments":{"method":"GET","url":"https://www.wikipedia.org/"}}}' \
    "JSON" \
    "{ cat /tmp/rpc; sleep 5; } | naos-mcp" \
    "echo NAOS-SMOKE-DETACHED"
echo "giving the started run its stored network and shell policies back..."
refused="$(network_decisions denied www.wikipedia.org)"
change_policy network "{\"kind\": \"network\", \"policy_id\": \"$network_policy\"}"
listed="$(mcp_calls shell list_dir allow)"
change_policy shell "{\"kind\": \"shell\", \"policy_id\": \"$shell_policy\"}"
guest \
    "cat > /tmp/rpc <<'JSON'" \
    '{"jsonrpc":"2.0","id":33,"method":"tools/call","params":{"name":"list_dir","arguments":{"path":"/naos/alpha"}}}' \
    '{"jsonrpc":"2.0","id":35,"method":"tools/call","params":{"name":"http_request","arguments":{"method":"GET","url":"https://www.wikipedia.org/"}}}' \
    "JSON" \
    "{ cat /tmp/rpc; sleep 5; } | naos-mcp" \
    "echo NAOS-SMOKE-REGRANTED"
echo "editing the model policy of the started run: beta is taken away, alpha serves one more model..."
models="{\"providers\": [{\"name\": \"alpha\", \"api\": \"openai\", \"url\": \"https://openai.example.com:$stub_port\",
  \"credential\": \"openai-key\", \"models\": [\"alpha-mini\", \"alpha-large\"]}],
  \"max_input_tokens\": 1000, \"max_output_tokens\": 1000}"
change_policy model "{\"kind\": \"model\", \"document\": $models}"
# shellcheck disable=SC2016  # the guest shell expands these, not this one
calls=(
    "cat > /tmp/added <<'JSON'"
    '{"model":"alpha-large","messages":[{"role":"user","content":"hi"}]}'
    "JSON"
    "cat > /tmp/removed <<'JSON'"
    '{"model":"beta-large","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}'
    "JSON"
    'wget -O - --header "content-type: application/json" --post-file /tmp/added "$OPENAI_BASE_URL/chat/completions"; echo'
    'wget -O - --header "content-type: application/json" --header "anthropic-version: 2023-06-01" --post-file /tmp/removed "$ANTHROPIC_BASE_URL/v1/messages"; echo'
)
guest "${calls[@]}" "echo NAOS-SMOKE-MODELS"
echo "giving the started run its stored model policy back..."
change_policy model "{\"kind\": \"model\", \"policy_id\": \"$model_policy\"}"
guest "${calls[@]}" "echo NAOS-SMOKE-MODELS-BACK"
check_live_policy
check_live_models
check_live_network
check_gates_tab
check_live_shell
check_shell_tab
check_model_tab
check_mcp_tab
echo "the agent asks for a host, a capability and a server; the fourth request is refused..."
ask_for_grants
echo "allowing them once by the api, for the window and for the run by the web..."
answer_grants
use_grants
echo "denying and revoking grants from naos-cli..."
cli_grants
echo "reading the console through the api and the terminal tab..."
wait_for 30 console_shipped
check_terminal
check_terminal_input
echo "suspending and resuming the run from the web and naos-cli..."
check_suspend
echo "run $run booted, stopping it from the run overlay..."
[ "$(web_post "$run" stop)" = "$web/runs/$run" ] || fail "stop did not return to the run"
wait_for 120 collected
check_states waiting_merge
check_merge_summary
check_page WAITING_MERGE
check_page_filters waiting_merge
wait_for 10 share_gone
if [ "$(workspace_tree)" != "$tree_before" ]; then
    echo "the guest changed the host workspace" >&2
    exit 1
fi
check_diff
echo "reading the diff on the changes tab..."
check_changes_tab
echo "editing the host workspace and merging, which conflicts..."
printf 'local\n' >"$TEMP_DIR/workspaces/alpha/notes.txt"
decide '{}'
wait_for 60 conflicted
check_merge_tab conflicts
[ ! -e "$TEMP_DIR/workspaces/alpha/added.txt" ] || fail "a conflicted merge wrote to the workspace"
echo "taking the agent's version of notes.txt..."
decide '{"notes.txt": "take"}'
wait_for 120 completed
check_merge_tab merged
check_run_view COMPLETED finished
check_summary COMPLETED 0
check_merge
echo "reading a merged path on both sides through the changes tab..."
check_content
echo "checking the audit timeline of the run..."
wait_for 60 audited
check_secrets
echo "checking the logs & audit tab of the run..."
check_run_logs
echo "checking the audit page..."
check_audit_page
echo "rerunning the run from its overlay, then stopping the copy..."
rerun_key="$(curl -fsS "$web/runs/$run/rerun" | sed -n 's/.*name="key" value="\([0-9a-f]*\)".*/\1/p')"
copy="$(web_post "$run" rerun "$rerun_key")"
[ "$(web_post "$run" rerun "$rerun_key")" = "$copy" ] || fail "one rerun key made two runs"
case "$copy" in "$web/runs/run_"*) ;; *) fail "rerun did not open a new run" ;; esac
web_post "${copy##*/}" stop >/dev/null
echo "starting two runs side by side, each with its own mcp policy and secret..."
check_isolation
echo "handing tasks to a sandbox over a2a..."
check_a2a
echo "handing tasks to a remote agent over a2a..."
check_remote_a2a
echo "driving a browser VM from the agent and taking it over..."
check_browser
echo "starting a run with each agent and sending messages through them..."
check_agents
echo "merging part of a run while it keeps writing..."
check_checkpoint
echo "starting, driving and merging a run from naos-cli..."
check_cli
echo "smoke test passed"
