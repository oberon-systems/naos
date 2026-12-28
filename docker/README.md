# naos stack

[Compose](https://docs.docker.com/compose/) file that brings up the naos
control plane from the published images: the
[api](https://github.com/oberon-systems/naos/blob/main/packages/api/README.md),
the [web ui](https://github.com/oberon-systems/naos/blob/main/packages/web/README.md)
and a [PostgreSQL](https://www.postgresql.org/) database. The same file serves a
local test stack and a real deployment; only `.env` differs between them. A
naos release publishes this file with all three images pinned by digest, and its
`install-stack.sh` sets it up, updates it when run again and, with
`uninstall`, removes it with its data; see
[docs/13-install.md](https://github.com/oberon-systems/naos/blob/main/docs/13-install.md).

The runner is not part of the stack. It needs KVM, virtiofsd and the host
workspace, so it runs on the host as a user unit and reaches the api over the
published port. `docker/api/Dockerfile` and `docker/web/Dockerfile` build the
two images the compose file pulls, each from the hashed lock next to it and
nothing else. A lock takes its versions from the root `requirements.txt`;
regenerate it after that file changes:

```bash
grep -v '^-e ' requirements.txt > /tmp/constraints.txt
echo 'setuptools==84.2.1' > /tmp/build.in
uv pip compile packages/api/pyproject.toml /tmp/build.in --extra server \
  -c /tmp/constraints.txt --generate-hashes --python-version 3.12 \
  --python-platform x86_64-unknown-linux-gnu --no-header -o docker/api/requirements.txt
```

The same command with `web` in place of `api` writes the web image's lock.

## Configure

Copy the example and fill it in. Every variable is documented in the file
itself; `NAOS_DB_PASSWORD`, the enrollment token hash, `NAOS_MASTER_KEYS` and
`NAOS_SECRET_KEYS` have no default and compose refuses to start without them.

```bash
cd docker
cp .env.example .env
chmod 600 .env
```

People log in by name and password, and the api keeps the users in its
database: `.env` holds no operator secret. A new database has one user,
`admin` with the password `admin`, and the api refuses everything but a new
password until that user sets one. Log in to the web ui first, or see
[03](https://github.com/oberon-systems/naos/blob/main/docs/03-api-design.md#users-and-groups).

A runner enrolls with a token of its own, so `.env` holds the hash of that one
token. Generate it, keep the token for the runner and write only its hash into
`.env`. `printf %s` matters: a trailing newline hashes to something else.

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
printf %s TOKEN | sha256sum | cut -d' ' -f1
```

The enrollment token is spent at registration: from then on the runner uses the
runner token the api issued it. Left unset, the hash closes registration, it
does not open it.

For a deployment, take `compose.yaml` from a naos release, which pins both
images by digest, set `NAOS_ALLOWED_MOUNT_ROOTS` to the directories a Run may mount
(`install-stack.sh` asks for them, or takes `--mount-roots`), and point `NAOS_WEB_API_BASE_URL` at the api as an operator's browser reaches
it. `NAOS_BIND` stays on `127.0.0.1` unless a reverse proxy terminating TLS
sits in front: passwords and session cookies must not cross the network in
plain http. `install-stack.sh` refuses any other bind without `--expose`, and
`NAOS_WEB_ALLOWED_HOSTS` then has to name the proxy's host.

## Run

```bash
docker compose pull
docker compose run --rm api naos-api migrate
docker compose up -d
docker compose ps
```

The api starts only on a database at the schema its image ships, and a new
database is empty, so `migrate` brings it there first. It prints the revision
the database ended at:

```text
database at 0001
```

Set `NAOS_DATABASE_AUTO_MIGRATE=true` in `.env` to let the api bring an empty
database to its schema by itself. It never upgrades one that already holds
data; see [Schema](../docs/03-api-design.md#schema).

To run the images built from this working tree instead of the published ones,
set `NAOS_API_IMAGE` and `NAOS_WEB_IMAGE` in `.env` to tags of your own, the
`:local` ones `.env.example` suggests for instance, and build them:

```bash
make -C docker images
make -C docker migrate
make -C docker up
```

`images` reads the same `.env`, so it tags exactly what compose then starts.
For a local stack with the runner and the admin already wired up, use
[dev/stack](../dev/stack/README.md) instead.

The api waits for the database to report healthy and refuses to start on a
database behind its schema. Check both services:

```bash
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/login
```

Expected output:

```text
{"status":"ok"}
200
```

The api answers 401 to everything under `/api/v1` that is not signed with a
credential a user got at login
([03](https://github.com/oberon-systems/naos/blob/main/docs/03-api-design.md#operator-credentials)).
`naos-api sign` in the api container logs in and prints the headers for one
call; `NAOS_PASSWORD_FILE` names a file holding your password:

```bash
headers="$(docker compose exec -T api naos-api sign GET /api/v1/runs \
    --api http://127.0.0.1:8000 --user admin --password-file - <"$NAOS_PASSWORD_FILE")"
curl -fsS -H @<(printf '%s\n' "$headers") http://127.0.0.1:8080/api/v1/runs
```

## Operate

Point the [runner](https://github.com/oberon-systems/naos/blob/main/packages/runner/README.md)
on the host at the published api and give it the file holding the enrollment
token. The runner is an unprivileged user process, so both paths are that
user's own; the token file is 0600 and the state directory is created 0700:

```bash
export NAOS_AGENT_API_URL=http://127.0.0.1:8080
export NAOS_AGENT_NAME=alpha
export NAOS_AGENT_STATE_DIR="$HOME/.local/state/naos/agent"
export NAOS_AGENT_ENROLLMENT_TOKEN_FILE="$HOME/.config/naos/enrollment"
runner
```

Leave `NAOS_AGENT_VM_DIR` alone unless you want it elsewhere: it defaults to
`~/.local/state/naos/runs`. The images the runner downloads live in `images/`
under it.

A registered runner shows up in three places: its own log, the
`credentials.json` the api issued it in the state directory, and a
`runner_registered` record in the audit trail.

```bash
headers="$(docker compose exec -T api naos-api sign GET /api/v1/audit \
    --api http://127.0.0.1:8000 --user admin --password-file - <"$NAOS_PASSWORD_FILE")"
curl -fsS -H @<(printf '%s\n' "$headers") http://127.0.0.1:8080/api/v1/audit
```

The Runners page of the web ui lists it as well.

Upgrading is a new tag, a migration and a restart. The api refuses to start
on a database behind the schema of its image, so back it up and migrate before
`up`. Stop the api first: an older one must not read or write the database
during or after a migration. Set every new variable of `.env.example` in
`.env` before you start:

```bash
docker compose pull
docker compose stop web api
(umask 077 && docker compose exec -T db pg_dump -U naos naos > naos.sql)
docker compose run --rm api naos-api migrate
docker compose up -d
```

The stack runs PostgreSQL 18, which does not start on the files of 17: it logs
`there appears to be PostgreSQL data in` and exits. The installer moves the
database itself, see [Upgrade](../docs/13-install.md#upgrade). By hand, dump the
database while the old `compose.yaml` is still in place:

```bash
docker compose stop web api
(umask 077 && docker compose exec -T db pg_dump -U naos naos > naos.sql)
docker compose down
```

Take the new `compose.yaml`, set `NAOS_DB_DATA` in `.env` to a new directory
that does not exist yet, and load the dump there. The old files stay where they
were until you remove them:

```bash
docker compose up -d --wait db
docker compose exec -T db psql -v ON_ERROR_STOP=1 --single-transaction -U naos naos < naos.sql
docker compose run --rm api naos-api migrate
docker compose up -d
```

A database the api built before migrations existed has tables but no
revision. `migrate` checks that its tables match the first revision and stamps
it there; when they differ it names them and changes nothing.

A backup from a release that did not encrypt secrets yet holds them as plain
text: once the new version works, delete it and rotate every secret.

The cluster and the keys in `.env` are the only state the stack keeps, and
without `NAOS_SECRET_KEYS` the stored secrets are lost. The cluster is kept in
the directory `NAOS_DB_DATA` names, or in the docker volume `naos_db` when it
is empty, so it never sits in the checkout. Back it up with the database
stopped, or with `pg_dump` while it runs:

```bash
(umask 077 && docker compose exec -T db pg_dump -U naos naos > naos.sql)
```

`docker compose down` keeps either. `down -v` removes the `naos_db` volume and
with it the cluster, but leaves a `NAOS_DB_DATA` directory alone. The installer
always names a directory.
