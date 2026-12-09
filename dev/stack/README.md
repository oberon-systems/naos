# Local stack

Naos on one machine in a single command: the
[compose stack](../../docker/README.md) - api, web ui and the database - from
images built out of this working tree, plus the
[runner](../../packages/runner/README.md) as your own user. Everything it
creates stays inside `dev/stack/local/`, so nothing touches `/etc` or
`/var/lib` and the whole setup is thrown away with `make clean`.

- [Kickstart](#kickstart)
- [Commands](#commands)
- [What it writes](#what-it-writes)
- [See the agent](#see-the-agent)

## Kickstart

The host needs [docker](https://docs.docker.com/engine/install/) with the
compose plugin, a Rust toolchain for the runner, and `make install` already run
in the repository root, because the secrets are generated with the virtualenv's
Python.

```bash
make kickstart
```

The first run writes the admin password and the enrollment token, fills
`docker/.env` from `.env.example` with the token's hash and the two `:local`
images in `NAOS_API_IMAGE` and `NAOS_WEB_IMAGE`, builds the two images and
`naos-runner`, starts compose with `NAOS_DATABASE_AUTO_MIGRATE=true`, so the api
brings the empty database to its schema, waits for `/healthz` and starts the
runner in the background.

A new database lets `admin` in with the password `admin` and asks for a new one
first. Kickstart makes that change itself, to the password in `local/admin`, so
you log in to the web ui as `admin` with that file's content. It tries
`local/admin` before `admin/admin`, so a stand already claimed costs no
refused login.

Every kickstart registers the project's newest image: it reads the newest
`image-<version>` release of the repository on GitHub and registers
`naos-agents-<version>.qcow2` as `naos-agents-<version>` through
`POST /api/v1/images`, with the url of the asset and the sha256 from
`SHA256SUMS`. When the release lists `naos-agents-<version>.json`, it checks
that file against `SHA256SUMS` and posts it as the `manifest`, which tells the
API the agents of the image and its console. It skips the post only when that digest is already in the
catalog, so a new release reaches a running stand on its next kickstart.
Every later run reuses the same secrets and skips whatever is already up.

Every run builds all three from this tree, before anything starts. Docker caches
its layers and cargo its crates, so an unchanged tree costs a moment, and the
stack never runs a binary older than the code in front of you.

An existing `docker/.env` is never rewritten. Kickstart compares the enrollment
hash in it against `local/enrollment` and stops when they differ, so a stack you
configured by hand keeps its own credentials: put that token into
`local/enrollment`, or start over with `make clean`. A changed admin password
works the same way: put it into `local/admin`.

The keys it does touch are the ones a release dropped or added. It removes
`NAOS_OPERATOR_TOKEN_SHA256` and `NAOS_WEB_OPERATOR_TOKEN_FILE`, left from the
shared operator token, and the old `local/operator`; it adds the image keys and
`NAOS_SECRET_KEYS` when the `.env` has no value for them.

For the same reason it refuses to write a new `docker/.env` while the docker
volume `naos_db` still holds a cluster: postgres keeps the password of its first
start, and a generated one would never match it. `make -C dev/stack clean`
empties both, or bring back the `.env` that cluster was created with.

Nothing is left half up: when the api does not answer within five seconds or
the runner does not enroll, kickstart prints the api log, stops the stack and
the runner, and exits.

All settings come from `docker/.env`, the same file compose reads, so the
printed urls follow `NAOS_BIND`, `NAOS_API_PORT` and `NAOS_WEB_PORT`.

## Commands

| Target                          | What it does                                |
| ------------------------------- | ------------------------------------------- |
| `make kickstart`                | Secrets, images, compose and the runner     |
| `make -C dev/stack runner`      | Run the runner in the foreground            |
| `make -C dev/stack down`        | Stop everything and empty the database      |
| `make -C dev/stack clean`       | `down`, then delete `local/` and `.env`     |

`runner` is the same agent with the same environment, attached to the terminal:
use it when you want its output live instead of tailing the log. Stop the
background one with `down` first.

`down` stops the runner and compose, empties the database from inside a
container and removes the `naos_db` volume, so nothing of the cluster stays in
the checkout. Secrets and `docker/.env` are left alone, so the next
`kickstart` comes back on the same credentials and an empty database the api
migrates again, and claims its admin again.

`clean` is `down` plus the secrets, the agent state and `docker/.env`, which
leaves nothing behind for the next `kickstart` to reuse.

## What it writes

| Path                              | What it is                                  |
| --------------------------------- | ------------------------------------------- |
| `local/admin`                     | Password of `admin`, mode 0600              |
| `local/enrollment`                | Enrollment token the runner reads, 0600     |
| `local/agent/`                    | `NAOS_AGENT_STATE_DIR`: `credentials.json`  |
| `local/agent.log`, `agent.pid`    | Output and pid of the background runner     |
| `docker/.env`                     | Compose settings, written once, mode 0600   |

The VM directory is not set, so the runner uses its XDG default,
`~/.local/state/naos/runs`, and keeps the images it downloads in `images/`
under it.

## See the agent

The runner registers once and then heartbeats. Three things say it worked, the
last one against the api url kickstart printed:

```bash
tail dev/stack/local/agent.log
cat dev/stack/local/agent/credentials.json
curl -fsS -H @<(.venv/bin/naos-api sign GET /api/v1/audit --api http://127.0.0.1:8080 \
    --user admin --password-file dev/stack/local/admin) http://127.0.0.1:8080/api/v1/audit
```

The audit trail holds a `runner_registered` record with the runner id, and the
Runners page of the web ui lists the runner.
