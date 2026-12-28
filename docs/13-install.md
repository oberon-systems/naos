# 13 - Install

A naos release, tagged `X.Y.Z` or `X.Y.Z-rcN`, is the stack as one version: the compose file
with the api and web images pinned by digest, and three installers that know the
runner, the VM images and naos-cli of that release. It is made of the newest component
releases (`naos-api-*`, `naos-web-*`, `runner-*`, `cli-*`, `image-*`, `sandbox-*`) at the
time it is tagged. This document installs, upgrades and checks a stack, its runners and naos-cli;
[Run Claude Code](agents/claude-code.md) then starts a first agent.

- [Install the stack](#install-the-stack)
- [First login](#first-login)
- [Install a runner](#install-a-runner)
- [Install naos-cli](#install-naos-cli)
- [Install from a checkout](#install-from-a-checkout)
- [Upgrade](#upgrade)
- [Uninstall](#uninstall)
- [Check a host](#check-a-host)
- [Cut a release](#cut-a-release)

## Install the stack

The stack needs [Docker Engine](https://docs.docker.com/engine/install/) with
the compose plugin, and a user in the `docker` group. Run the installer as that
user; it uses `sudo` only for the system layout.

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-stack.sh | sh
```

Without flags it asks where the stack goes, which address and ports to publish,
which host directories a Run may mount and whether to install the systemd unit.
A host holds one stack: both layouts are the same compose project, so the
installer refuses a second one in the other layout. The database and the
nonce cache sit on an internal network with the api alone; the web container
reaches only the api.
Every question has a flag, `--help` lists them, and `--yes` takes the defaults:

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-stack.sh | sh -s -- --layout system --bind 127.0.0.1 --mount-roots /srv/workspaces --yes
```

`--mount-roots /srv/alpha,/srv/beta` sets `NAOS_ALLOWED_MOUNT_ROOTS` in `.env`.
Each directory is an absolute path; the runner mounts it, so it has to exist on
the runner host, not on the stack host. Without mount roots no Run can mount
anything, and the installer warns at the question and again after the install.
An upgrade keeps them and asks again only while they are empty; `--mount-roots`
changes them.

| Layout | Compose, `.env`, token | Database | Unit |
|---|---|---|---|
| `xdg` | `~/.config/naos/stack` | `~/.local/share/naos/stack` | `naos-stack.service`, user unit |
| `system` | `/opt/naos` | `/opt/naos/db` | `naos-stack.service`, system unit |

The installer runs the doctor first and stops on any problem. Then it downloads
the release files, checks them against `SHA256SUMS`, writes `.env`, with the
master key that signs login credentials, and the runner enrollment token under
`secrets/` when they do not exist yet, pulls the images, starts the unit and
registers the VM image of the release with its agents manifest, so the web UI
and the api know which agents the image holds. `naos-api register-image` in the
api container writes that image, audited as `system`, so the installer holds no
login. It prints the web and api urls, the token file and the command that
installs a runner. A user unit needs linger to outlive your login, and the
installer asks for it.

`--release X.Y.Z` installs another release than the latest. The script also
runs from a download (`sh install-stack.sh`) or from a checkout
(`sh release/install-stack.sh`); either way it installs the latest release
unless told otherwise.

The web UI answers `localhost` and every address in `127.0.0.0/8`, so `--bind`
takes any of them, such as `127.0.0.2`. An upgrade adds the network to
`NAOS_WEB_ALLOWED_HOSTS` in `.env` when the stack is bound to loopback and keeps
the hosts already there.

Any other `--bind` needs `--expose`: logins and session cookies would cross the
network, so put a reverse proxy terminating TLS in front and name its host in
`NAOS_WEB_ALLOWED_HOSTS`.

## First login

Open the web url the installer printed and log in as `admin` with the password
`admin`. The web UI asks for a new password at once, at least 12 characters,
and nothing else works until you set it; the api refuses the same calls with
403 `password_change_required`. Then create a user for each person on the Users
page and give them groups instead of sharing `admin`
([03](03-api-design.md#users-and-groups)).

Until that first change, anyone who reaches the web UI can claim `admin`. Keep
the stack on loopback, the default, until you have logged in once.

### Reset a forgotten password

Another admin resets a password on the Users page. When no admin can log in, run
`naos-api reset-password` inside the api container of the running stack. Go to
the directory of its `compose.yaml` first, `/opt/naos` with the system layout:

```bash
cd ~/.config/naos/stack
docker compose exec api naos-api reset-password admin
```

Do not run `naos-api` on the host itself: only the container has the address and
the password of the database, and elsewhere the command stops with
`NAOS_DATABASE_URL not set`.

The command asks for the new password twice, at least 12 characters. It is
temporary: the web UI asks for another at the next login. The reset ends the
user's sessions, lifts the lock that failed logins set and is written to the
audit log. Whoever can run it already controls the database, so it needs no
login, and the api has no route for it.

## Install a runner

A runner host needs Linux on x86_64 with KVM, `/dev/vhost-vsock`, QEMU, git,
virtiofsd 1.13 or newer and unprivileged user namespaces; the doctor names
whatever is missing. Run the installer as the user the runner runs as, with the
enrollment token the stack installer wrote:

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-runner.sh | sh -s -- --api-url http://192.0.2.10:8080 --enrollment-token-file ./enrollment
```

Without a token file it asks for the token on the terminal and does not echo
it. The token never goes on the command line.

| Layout | Binaries | Settings and token | State | Unit |
|---|---|---|---|---|
| `xdg` | `~/.local/share/naos/bin`, `~/.local/bin/naos-runner` | `~/.config/naos` | `~/.local/state/naos/agent` | user unit |
| `system` | `/usr/local/libexec/naos-runner`, `/usr/local/bin/naos-runner` | `/opt/naos/runner` | `/opt/naos/runner/state` | system unit, `User=` you |

Both layouts put `naos-runner` on the usual `PATH`, so
`naos-runner console <run-id>` works from any directory; the installer says
so when `~/.local/bin` is missing from it. An upgrade of the system layout
removes the former `/usr/local/bin/runner`.

In the system layout root runs `/usr/local/bin/naos-runner`, so every directory on
the way to its binary is root's. The stack's system layout gives `/opt/naos`
to the installing user, who is also the runner's user and could rename a
directory inside it, so the binaries live in `/usr/local/libexec/naos-runner`.
An upgrade removes the old `/opt/naos/runner-bin`.

The other flags are `--name`, `--capacity`, `--zone`, `--labels`,
`--web-url`, `--allowed-unsecured-connections`,
`--systemd`/`--no-systemd`, `--linger`/`--no-linger`, `--release` and `--yes`;
`--help` lists them. Give `--web-url` when the web UI runs where a Run's MCP
server could reach it, on this host above all
([08](08-mcp-gate.md#local-servers)). A first install on a terminal asks for
`--allowed-unsecured-connections` when it is not given: the `IP:PORT` of
plain http MCP servers off loopback, `none` by default. Without a terminal, or
with `--yes`, it asks nothing and the list stays empty. The installer stops on
a name or a malformed address in the list, `localhost` included, before it
installs anything. The settings land in `runner.env`, which the unit hands
to the runner through `NAOS_AGENT_ENV_FILE`.

A runner listens on no port until its direct console is turned on from the
runner popup in the web ([03](03-api-design.md#direct-console)). Then open
the port it names from where operators run naos-cli, and only from there.

## Install naos-cli

naos-cli, the terminal client ([14](14-cli.md)), goes on any Linux machine an
operator works from, x86_64 or aarch64. It needs `curl` and `sha256sum` to
install and nothing at run time: it is one static binary.

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-cli.sh | sh
```

| Layout | Binary |
|---|---|
| `system` | `/usr/local/bin/naos-cli`, through `sudo` when that directory is not yours, the default |
| `xdg` | `~/.local/bin/naos-cli`, no `sudo` |

The installer of a release carries the version of naos-cli and the sha256 of
both binaries, written in by the release itself, and refuses a download that
does not match. Replacing a binary and its checksum therefore takes two
releases, not one. `--release X.Y.Z` runs the installer of that release
instead, checked against its `SHA256SUMS`.

naos-cli is also on [crates.io](https://crates.io/crates/naos-cli), built
from source by `cargo install naos-cli`.

## Install from a checkout

`--from-source` installs the code of a naos checkout instead of a release, to
try it before it is released. Both installers take the checkout as `DIR`, or
the one they are in when it is left out, and ask the same questions as for a
release.

```bash
release/install-stack.sh --from-source
release/install-runner.sh --from-source --api-url http://127.0.0.1:8080 \
  --enrollment-token-file ~/.config/naos/stack/secrets/enrollment
release/install-cli.sh --from-source --layout xdg
```

The stack builds the api and web images from `docker/` and tags them
`local-<commit>`, with `-dirty` when the tree holds uncommitted changes. It
takes `compose.yaml` and `.env.example` from the checkout and pulls only the
database and the cache. The VM images are not built: the installer registers the
newest `image-*` release, or the one `--image X.Y.Z` names, and the newest
`sandbox-*` release, or the one `--sandbox X.Y.Z` names, each checked against the
`SHA256SUMS` of its release. Without a sandbox release it registers no sandbox
image. The runner is built with
`cargo build --release --locked` and installed as `runner-local-<commit>`, so
the doctor also asks for `cargo`. naos-cli is built the same way, without the
musl target, and installed over the one in the layout.

A checkout install upgrades like a release, and a release install over it, or
the other way round, is an ordinary upgrade. Run the installer again after a
`git pull` to install the new commit. Pass `--from-source` to `doctor` and
`uninstall` as well: without it the script of the latest release runs them.

## Upgrade

To update, run the same install command again, or pass `update`, which is the
same as no command: the installer updates what is installed to the new release. It finds the layout and the settings of what is
installed and asks nothing it already knows. The stack keeps `.env`, the token, the users and the
database, saves the old `compose.yaml` as `compose.yaml.prev`, pulls the new
images, stops the api and the web UI, saves the database to `backups/` next to
`.env`, migrates it, restarts the unit and registers the new VM image. A stack from before per-person
logins loses its shared operator token: the upgrade removes it from `.env` and
`secrets/`, and you log in as `admin`/`admin` the first time. If the
backup or the migration fails, the previous version is started again. The
installer does not remove old backups, and it refuses to upgrade a stack whose
database is elsewhere (`NAOS_DB_HOST`).

### Move the database to PostgreSQL 18

A stack whose database is still PostgreSQL 17 is moved to 18 during the upgrade,
once. The installer reads the size of the database, says how long the move takes
and asks before it changes anything. The estimate comes from the size alone, so
a slow disk can take longer. The stack is down meanwhile.

With `--migrate-postgres` it prints the estimate and starts. Without a terminal,
or with `--yes`, the flag is required; without it the installer stops and
changes nothing:

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-stack.sh | sh -s -- update --migrate-postgres
```

The move needs free space for two more copies of the database and 1 GiB. The
installer dumps the old database to `backups/`, loads it into a new one and
compares the row count of every table. If a step fails, or you press Ctrl-C, it
removes the new copy and starts the previous version on the untouched old files.

Only the database of naos is moved, not roles or other databases you added to
the server. Once the new version answers, the old files are kept in `17/` next
to the new ones, and the installer prints the command that removes them.

The runner installs the new binary next to the old ones, moves the `runner`
link and restarts its unit; pointing the link back is the rollback. Its unit
sets `KillMode=process`, so a restart leaves running VMs alone and the new
runner takes them back. A unit from an older release does not have the setting
until the installer writes it again, and a restart before that can end the VMs.

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-stack.sh | sh -s -- update
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-runner.sh | sh -s -- update
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-cli.sh | sh -s -- update
```

naos-cli is written next to the old binary and moved over it, so a naos-cli
that is running keeps its file. Its login stays.

A checkout updates with `release/install-stack.sh update --from-source`. When
`--release` names a release whose installer is older than `update`, the
command is dropped before that installer runs, so it installs as without one.

Secrets are encrypted with the key in `NAOS_SECRET_KEYS`, which the installer
adds to `.env` once and never replaces. Keep a copy of it apart from the
backups: without it the stored secrets are lost. The first upgrade to a release
that encrypts secrets leaves a backup that holds them as plain text, and the
installer names the file. Check the stack, delete that file, then rotate every
secret.

Arguments reach a piped script only after `sh -s --`; `sh uninstall` or
`sh doctor` makes `sh` look for a file of that name.

## Uninstall

`uninstall` removes everything the installer put on the host. It lists what
goes and asks first; `--force` removes without asking, and without a terminal
it is required.

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-runner.sh | sh -s -- uninstall
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-stack.sh | sh -s -- uninstall --force
```

| Installer | Removed |
|---|---|
| `install-runner.sh` | the unit, the `runner` link, the binaries, `runner.env`, the enrollment token, the state, the Run data |
| `install-stack.sh` | the unit, the containers, volumes and images, `compose.yaml`, `.env`, the tokens, the database and its backups |
| `install-cli.sh` | the binary of the layout, after `naos-cli logout` ends its credentials on the API and deletes its session file |

The Run data is `vm_*`, `images/` and `archive/` in `NAOS_AGENT_VM_DIR`, by
default `~/.local/state/naos/runs` in both layouts; other files there stay.
`archive/` holds the agent's changes and the merge backups of host files, so
copy what you need first. `uninstall` warns about changes that may not be
merged, with `--force` too, and stops while a VM still runs. It checks before
it stops the runner, so you can end the Runs the usual way and run it again. If
the runner no longer works, it prints the command that stops its VMs; what
the agent changed in them is not collected then.

Give `install-cli.sh uninstall` the `--layout` it was installed with.
The api keeps the record of a removed runner. Linger stays on. An installer
that turned it on says so; before `loginctl disable-linger`, check that none of
your other user units needs it.

## Check a host

Both installers run their doctor on their own:

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-stack.sh | sh -s -- doctor
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-runner.sh | sh -s -- doctor
```

Expected on a ready host:

```text
install-stack: doctor: the host can run the stack
install-runner: doctor: the host can run the runner
```

Otherwise each problem is listed with its fix, and the exit status is 1.

## Cut a release

Release the components first, then bump the stack. Each component is bumped
in its own directory and tagged with its prefix; naos-cli, for one:

```bash
cd packages/cli
cz bump
git push origin main "$(git tag --list 'cli-*' --sort=-v:refname | head -n 1)"
```

The `cli-X.Y.Z` tag starts `.github/workflows/cli.yml`. It checks that the tag
is the crate's version, builds static binaries for x86_64 and aarch64,
publishes them with `SHA256SUMS` as a release that is not the latest, and
publishes the crate to crates.io through the `crates-io` environment, unless
that version is already there.

Then bump the stack. `cz bump` in `release/`
writes the section of `release/CHANGELOG.md`: the api, web, runner, cli, image
and sandbox commits since the previous release, breaking changes first, then
grouped by type.

```bash
cd release
cz bump
git push origin main "$(sed -n 's/^  version: //p' .cz.yaml)"
```

A release candidate is bumped the same way with `cz bump 1.0.0-rc0` for the
first one and `cz bump --prerelease rc` for the next. It is published as the
latest release too, so the installers pick it up.

The tag starts `.github/workflows/release.yml`. It takes the newest release of
every component, pins the api and web images by digest in `compose.yaml`,
writes the runner, cli, image and sandbox versions into the installers and
publishes them as the latest release. It fails when a component has no release
yet. Component releases are published as not latest, so
`releases/latest` always names a naos release.
