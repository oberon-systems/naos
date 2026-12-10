# naos-cli

The terminal client of [naos](https://github.com/oberon-systems/naos). It
logs in to the naos API, starts Runs from profiles, works in their console and
merges what the agent changed, either after the Run stops or while it goes on.
It is one static binary for Linux on x86_64 and aarch64, with nothing to
install next to it.

- [Install](#install)
- [Log in](#log-in)
- [Start and attach](#start-and-attach)
- [Merge](#merge)
- [Build from source](#build-from-source)

## Install

The installer of a naos release puts the naos-cli of that release in
`/usr/local/bin`, through sudo when it needs to. `--layout xdg` puts it in
`~/.local/bin` instead.

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-cli.sh | sh
```

To update, run the same command again. `uninstall` logs naos-cli out and
removes it; it asks first, `--force` does not:

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-cli.sh | sh -s -- uninstall
```

From [crates.io](https://crates.io/crates/naos-cli) instead:

```bash
cargo install naos-cli
```

## Log in

naos-cli talks to the API over https, or over plain http to this host only.
It uses no proxy and follows no redirect. The password is asked on the
terminal with the echo off and is never stored.

```bash
naos-cli login --api https://naos.example.com --user alpha
naos-cli whoami
```

What a login keeps is a credential and its signing key, in
`$XDG_STATE_HOME/naos-cli/session.json` (`~/.local/state` when unset), readable
by you only. The credential lasts an hour and is renewed while you use it, for
at most twelve hours after the login. `naos-cli logout` ends every credential
of the user on the API and deletes the file.

For a script, the password comes from the first line of stdin, and the API and
the user from `NAOS_API_URL` and `NAOS_USER`:

```bash
naos-cli login --password-stdin < password.txt
```

## Start and attach

```bash
naos-cli profiles
naos-cli run alpha
naos-cli runs --state active
naos-cli attach run_0123456789abcdef0123456789abcdef
naos-cli stop run_0123456789abcdef0123456789abcdef
```

`run` starts a Run from the profile, on the newest image unless `--image`
names one by id, name, version or `name:version`. It waits until the Run has
started and attaches to its console; `--detach` prints the Run id instead.

The console is the guest's own terminal. Ctrl-] detaches and leaves the Run
going. Your window size becomes the guest's while you hold the keyboard. When
someone takes the keyboard in the web, your next key takes it back.

## Merge

`merge` reviews the changes of a stopped Run and writes the chosen ones to the
host. `merge --now` does the same while the Run goes on: it takes a checkpoint,
which freezes the workspace for a moment and copies it, and the Run keeps
working.

```bash
naos-cli merge run_0123456789abcdef0123456789abcdef --list
naos-cli merge run_0123456789abcdef0123456789abcdef --diff src/app.py
naos-cli merge run_0123456789abcdef0123456789abcdef --path src/app.py --path docs
naos-cli merge run_0123456789abcdef0123456789abcdef --now --all
naos-cli merge run_0123456789abcdef0123456789abcdef --now --reject
```

On a terminal, without a choice on the command line, `merge` lists the entries
and asks. Sensitive entries, and entries an earlier checkpoint left out and the
agent has not touched since, start unselected. A path that needs another path,
such as a file in a created directory, brings it along.

```text
  1 3-5          select or unselect entries by number
  a | n          select all | none
  d N            show the diff of entry N
  r N take|skip|export   resolve the conflict on entry N
  l              list again
  m              merge what is selected
  x              reject the whole diff
  q              leave without deciding
```

When the host changed a path since the agent's copy, the runner reports a
conflict and applies nothing. Resolve it with `r N take|skip|export`, or with
`--resolve PATH=take|skip|export` on the command line, and merge again.

## Build from source

```bash
cargo build --release -p naos-cli
cargo test -p naos-cli
```

The binary lands in `target/release/naos-cli`. A static build needs the
musl target and `musl-gcc`:

```bash
rustup target add x86_64-unknown-linux-musl
cargo build --release --locked -p naos-cli --target x86_64-unknown-linux-musl
```
