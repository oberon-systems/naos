# 14 - CLI

naos-cli is the terminal client of naos: everything an operator does with a
Run from the web, done from a shell. It logs in, starts Runs from profiles,
works in their console and merges what the agent changed, after the Run stops
or while it goes on. It is one static Rust binary for Linux on x86_64 and
aarch64, with no runtime, no virtualenv and nothing to install next to it.
How to install it is in [13](13-install.md#install-naos-cli), and how to use
it day to day in [packages/cli/README.md](../packages/cli/README.md).

- [Design](#design)
- [Commands](#commands)
- [Credentials](#credentials)
- [Console](#console)
- [Merge](#merge)
- [Errors](#errors)
- [Tests](#tests)

## Design

naos-cli talks to the API and to nothing else, over the same signed routes as
the web ([03](03-api-design.md#operator-credentials)). It holds no
permission of its own: the API checks every call against the groups of the
user who logged in, and a refusal is shown as the API names it. The runner
opens no port for it; the console goes through the API like the web
terminal.

```text
naos-cli --https--> naos-api --ws--> naos-runner --> VM
```

The crate is `packages/cli` in the cargo workspace, with its modules under
`src/libs/`:

| Module | What it does |
|---|---|
| `api` | the HTTP client, the transport rules, request signing and credential renewal |
| `sign` | the operator signature, HMAC-SHA256 over method, target, time, nonce and body hash |
| `store` | the session file under `$XDG_STATE_HOME/naos-cli/` |
| `commands` | login, whoami, profiles, run, runs, stop, suspend, resume |
| `console` | raw mode through `rustix`, the attach socket, resize and detach |
| `merge` | the final merge and the checkpoint merge, with the picker in `merge/pick.rs` |
| `diff` and `content` | reading both sides of an entry in ranges and showing their difference |

## Commands

| Command | What it does |
|---|---|
| `login` | asks for the password and keeps the credential the API issues |
| `logout` | ends every credential of the user on the API and deletes the session file |
| `whoami` | the user, its features and when the credential ends |
| `profiles` | lists the profiles, `--query` narrows them |
| `run PROFILE` | starts a Run from a profile, waits until it is STARTED and attaches; `--detach` prints its id |
| `runs` | lists the Runs, `--state active`, `queued`, `waiting_merge` or `failed` |
| `attach RUN` | works in the console of a Run |
| `stop RUN` | stops a Run; its changes wait for a merge |
| `suspend RUN` | pauses a started Run's VM; `runs` shows it SUSPENDED |
| `resume RUN` | lets a suspended Run's VM go on |
| `merge RUN` | reviews and merges the changes of a stopped Run |
| `merge RUN --now` | the same while the Run goes on, through a checkpoint |
| `grants RUN` | lists what the agent asked for and what it holds, with the reason |
| `grant RUN GRANT once\|timed\|run` | allows a request, named by its seq or id |
| `deny RUN GRANT` | denies a request |
| `revoke RUN GRANT` | takes an allowed grant back |

`run` takes the newest image unless `--image` names one by id, name, version
or `name:version`, and `--runner` asks for a runner by id.

The agent writes the reason of a grant request, so `grants` prints it with
every control and bidi character turned into a space: it cannot move the
cursor or reorder the line it sits on ([08](08-mcp-gate.md#grants)).

## Credentials

naos-cli never stores the password. `login` reads it from the terminal with
the echo off, or from the first line of stdin with `--password-stdin`, and
sends it once to the API's login route. What it keeps is the credential and
its signing key, in `session.json` under `$XDG_STATE_HOME/naos-cli/`, or
`~/.local/state/naos-cli/`, in a 0700 directory with mode 0600. A file that
other users can read is refused. There is no keyring, since the static build
has no D-Bus.

A credential lasts an hour. Five minutes before its end, the next call swaps
it for a new one, which the API allows for up to twelve hours after the
login; after that, or after a logout anywhere, every call says to log in
again.

The API URL must be `https`, or plain `http` to `localhost` or a loopback
address only, and carry no user, query or fragment. naos-cli uses no proxy,
follows no redirect and gives every request 30 seconds. Ids that go into a
path are checked to be ids, so a value from the command line cannot change
the route it is sent to.

## Console

`attach` and `run` take `--via auto|direct|api`. `api` opens
`WS /api/v1/runs/{run_id}/attach?replay=none` with the view `terminal`
([03](03-api-design.md#console)). `direct` asks the API for a ticket and dials
the runner the API names, over TLS 1.3, trusting only the certificate whose
sha256 the API gave ([03](03-api-design.md#direct-console)). `auto`, the
default, tries `direct` and falls back to `api`, quietly when the runner's
direct console is off and with one line on stderr when the dial fails. It starts at the live end rather
than replaying the log, and its first frame takes the keyboard and has the
guest draw the screen again at the size of your terminal.

The terminal is in raw mode while attached, so every key goes to the guest.
`Ctrl-]` detaches and leaves the Run going. A change of the window size goes
to the guest at once, and the size is sent again every five seconds so the
claim does not age out. When someone takes the keyboard in the web, the
console goes on showing their screen, and your next key takes it back.

## Merge

`merge` without `--now` waits for a stopping Run to finish collecting, then
works on its final diff ([09](09-overlay-and-merge.md#merge)). `merge --now`
on a STARTED Run joins its open checkpoint, or asks for a new one, and waits
while the runner takes the copy ([09](09-overlay-and-merge.md#checkpoints)).
Both then work the same way:

- `--list` prints the entries and `--diff ENTRY` the difference of one, by
  number or path.
- `--all`, `--path ENTRY` (repeated) or `--reject` decide without asking, and
  `--resolve PATH=take|skip|export` resolves a conflict.
- Without a choice, on a terminal, it lists the entries and asks; without a
  terminal it lists them and fails.

The picker starts with every entry selected except the rejected, the
sensitive and those left out before
([09](09-overlay-and-merge.md#left-out-before)). Selecting an entry brings
along what it needs, such as the created directory above it, and the picker
says what it added. After a decision, naos-cli waits for the runner. A
conflict on a terminal is shown and asked again; from a script it fails and
names the paths to resolve. The report lists what was applied, skipped,
exported and backed up.

## Errors

naos-cli exits 0 on success and 1 on any error, with one line on stderr that
starts with `naos-cli:`. An API refusal shows its status and the code and
error id the API gave, such as
`the api answered 409: checkpoint_merge_never (error 0123456789abcdef0123456789abcdef)`;
the API's log keeps the text under that id.

## Tests

`cargo test -p naos-cli` covers the signature against the API's own vectors,
the session file and its modes, the transport rules, the console session over
a fake socket, the direct dial and its certificate pin, the content reader and
the picker. The smoke test (`make smoke`) drives the built binary against a
real stack: login, profiles, `run --detach`, attach through a pseudo-terminal
both straight from the runner and through the API, `merge --now` with `--list`,
`--diff` and `--path`, suspend, resume, stop of a suspended Run, the final
`merge --list` and `--all`, and logout.
