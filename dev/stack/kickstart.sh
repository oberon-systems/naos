#!/usr/bin/env bash
set -euo pipefail

: "${ROOT:?}" "${LOCAL:?}" "${MAKE:=make}"

compose="$ROOT/docker"
env_file="$compose/.env"
runner="$ROOT/target/release/naos-runner"
python="$ROOT/.venv/bin/python"

fail() {
    echo "$*" >&2
    exit 1
}

token() {
    "$python" -c "import secrets; print(secrets.token_urlsafe(32), end='')"
}

digest() {
    sha256sum "$1" | cut -d' ' -f1
}

keep_token() {
    if [ ! -f "$LOCAL/$1" ]; then
        (
            umask 077
            token >"$LOCAL/$1"
        )
    fi
}

wait_for() {
    local seconds="$1"
    shift
    until "$@"; do
        seconds=$((seconds - 1))
        if [ "$seconds" -le 0 ]; then return 1; fi
        sleep 1
    done
}

master_key() {
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n'
}

check_hash() {
    grep -qx "$1=$(digest "$LOCAL/$2")" "$env_file" ||
        fail "$env_file holds another $1: put its token in $LOCAL/$2, or run make clean"
}

api_image=ghcr.io/oberon-systems/naos-api:local
web_image=ghcr.io/oberon-systems/naos-web:local

# An .env written before a key existed gets it added in place. Nothing else in
# it is touched: an .env is edited by hand and must survive that.
fill_key() {
    local key="$1" value="$2"
    if [ -n "$(sed -n "s/^$key=//p" "$env_file")" ]; then return; fi
    if grep -q "^$key=" "$env_file"; then
        sed -i "s|^$key=.*|$key=$value|" "$env_file"
    else
        printf '%s\n' "$key=$value" >>"$env_file"
    fi
    echo "set $key=$value in $env_file"
}

# Unlike fill_key it never prints what it adds, and a key that is there is never replaced.
fill_secret_key() {
    if grep -q '^NAOS_SECRET_KEYS=.' "$env_file"; then return; fi
    sed -i -e "/^NAOS_SECRET_KEYS=/d" -e "/^NAOS_SECRET_KID=/d" "$env_file"
    printf 'NAOS_SECRET_KEYS={"k1":"%s"}\nNAOS_SECRET_KID=k1\n' "$(master_key)" >>"$env_file"
    echo "added NAOS_SECRET_KEYS to $env_file"
}

# Postgres keeps the password of its first start, so a generated one and a
# cluster from an older .env never match.
write_env() {
    if [ -f "$env_file" ]; then
        sed -i -e "/^NAOS_OPERATOR_TOKEN_SHA256=/d" -e "/^NAOS_WEB_OPERATOR_TOKEN_FILE=/d" "$env_file"
        check_hash NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256 enrollment
        fill_key NAOS_API_IMAGE "$api_image"
        fill_key NAOS_WEB_IMAGE "$web_image"
        fill_secret_key
        return
    fi
    if docker volume inspect naos_db >/dev/null 2>&1; then
        fail "the docker volume naos_db is a cluster of an older $env_file:" \
            "make -C dev/stack down removes it, or write the .env it belongs to yourself"
    fi
    sed -e "s|^# NAOS_API_IMAGE=.*|NAOS_API_IMAGE=$api_image|" \
        -e "s|^# NAOS_WEB_IMAGE=.*|NAOS_WEB_IMAGE=$web_image|" \
        -e "s|^NAOS_DB_PASSWORD=.*|NAOS_DB_PASSWORD=$(token)|" \
        -e "s|^NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256=.*|NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256=$(digest "$LOCAL/enrollment")|" \
        "$env_file.example" >"$env_file"
    sed -i -e "/^NAOS_MASTER_KEYS=/d" -e "/^NAOS_MASTER_KID=/d" "$env_file"
    printf 'NAOS_MASTER_KEYS={"k1":"%s"}\nNAOS_MASTER_KID=k1\n' "$(master_key)" >>"$env_file"
    fill_secret_key
    chmod 600 "$env_file"
    echo "wrote $env_file"
}

# The stack has one source of settings, so the urls here are the ones compose published.
settings() {
    [ -f "$env_file" ] || fail "no $env_file yet: run make kickstart"
    set -a
    # shellcheck disable=SC1090
    . "$env_file"
    set +a
    api="http://${NAOS_BIND:-127.0.0.1}:${NAOS_API_PORT:-8080}"
    web="http://${NAOS_BIND:-127.0.0.1}:${NAOS_WEB_PORT:-8000}"
    name="${NAOS_AGENT_NAME:-alpha}"
}

signed() {
    "$ROOT/.venv/bin/naos-api" sign "$@" --api "$api" --user admin --password-file "$LOCAL/admin"
}

# A new database starts with admin/admin to be changed; the stand changes it to local/admin.
claim_admin() {
    "$python" - "$api" "$LOCAL/admin" <<'PY'
import json
import sys
import time
import urllib.error
import urllib.request

from naos_api import credentials

api, path = sys.argv[1], sys.argv[2]
chosen = open(path).read()


def post(route, body, issued=None):
    data = json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if issued is not None:
        headers |= credentials.headers(issued, "POST", route, data, int(time.time()))
    request = urllib.request.Request(api + route, data=data, headers=headers)
    return json.load(urllib.request.urlopen(request, timeout=10))


def login(password):
    try:
        return post("/api/v1/auth/login", {"name": "admin", "password": password})
    except urllib.error.HTTPError as err:
        if err.code != 401:
            raise
        return None


if login(chosen):
    sys.exit()
first = login("admin")
if first is None or not first["must_change"]:
    sys.exit(f"admin logs in with neither {path} nor admin: put its password in {path}")
issued = credentials.Issued(first["credential"], first["key"], first["expires_at"])
post("/api/v1/auth/password", {"current": "admin", "new": chosen}, issued)
print(f"changed the first admin password to the one in {path}")
PY
}

has_digest() {
    curl -fsS -H @<(signed GET /api/v1/images) "$api/api/v1/images" |
        "$python" -c "import json, sys; sys.exit(sys.argv[1] not in [i['digest'] for i in json.load(sys.stdin)])" "$1"
}

# Every start registers the project's newest image; the id carries the version because
# the catalog keeps one image per id. Its manifest tells the api the agents and the console.
register_image() {
    local repo version release image sums sum manifest="" stated=""
    repo="$(git -C "$ROOT" remote get-url origin |
        sed -E 's#^(git@github\.com:|https://github\.com/)##; s#\.git$##')"
    # The repository tags runners and packages as well, so the newest image- tag is taken.
    version="$(curl -fsSL "https://api.github.com/repos/$repo/releases?per_page=100" |
        sed -n 's/.*"tag_name": *"image-\([^"]*\)".*/\1/p' | head -n 1)"
    [ -n "$version" ] || fail "no image release in $repo"
    release="https://github.com/$repo/releases/download/image-$version"
    image="naos-agents-$version.qcow2"
    sums="$(curl -fsSL "$release/SHA256SUMS")"
    sum="$(awk -v name="$image" '$2 == name { print $1 }' <<<"$sums")"
    [ -n "$sum" ] || fail "$image is not listed in $release/SHA256SUMS"
    if has_digest "sha256:$sum"; then return; fi
    manifest="$(awk -v name="${image%.qcow2}.json" '$2 == name { print $1 }' <<<"$sums")"
    if [ -n "$manifest" ]; then
        local file
        file="$(mktemp)"
        curl -fsSL -o "$file" "$release/${image%.qcow2}.json"
        [ "$(sha256sum "$file" | cut -d' ' -f1)" = "$manifest" ] ||
            fail "${image%.qcow2}.json does not match $release/SHA256SUMS"
        stated=", \"manifest\": $(cat "$file")"
        rm -f "$file"
    fi
    local body="{\"id\": \"naos-agents-$version\", \"version\": \"$version\", \"digest\": \"sha256:$sum\", \"url\": \"$release/$image\"$stated}"
    curl -fsS -o /dev/null -H @<(signed POST /api/v1/images --data "$body") \
        -H "Content-Type: application/json" --data-binary "$body" "$api/api/v1/images"
    echo "registered $image from $release"
}

agent_pid() {
    [ -f "$LOCAL/agent.pid" ] || return 1
    local pid
    pid="$(cat "$LOCAL/agent.pid")"
    kill -0 "$pid" 2>/dev/null || return 1
    echo "$pid"
}

agent_env() {
    export NAOS_AGENT_API_URL="$api"
    export NAOS_AGENT_NAME="$name"
    export NAOS_AGENT_STATE_DIR="$LOCAL/agent"
    export NAOS_AGENT_ENROLLMENT_TOKEN_FILE="$LOCAL/enrollment"
}

# Everything the stack runs is built from this tree every time. Docker caches its
# layers and cargo its crates, so an unchanged tree costs a moment - while a binary
# kept because it merely exists is a stack running code nobody has in front of them.
build_runner() {
    cargo build --release -p naos-runner --manifest-path "$ROOT/Cargo.toml"
}

build() {
    "$MAKE" -C "$compose" images
    build_runner
}

# Half a stack is worse than none: anything that fails after compose is up
# takes the stack and the runner down with it.
rollback() {
    local status=$?
    echo "kickstart failed, stopping the stack" >&2
    down
    exit "$status"
}

kickstart() {
    [ -x "$python" ] || fail "no virtualenv in $ROOT: run make install there first"
    [ -d "$LOCAL" ] || mkdir -m 700 "$LOCAL"
    rm -f "$LOCAL/operator"
    keep_token admin
    keep_token enrollment
    write_env
    settings
    build
    "$MAKE" -C "$compose" up NAOS_DATABASE_AUTO_MIGRATE=true
    trap rollback EXIT
    if ! wait_for 5 curl -fs -o /dev/null "$api/healthz"; then
        (cd "$compose" && docker compose logs --tail 20 api) >&2
        fail "the api did not answer at $api/healthz"
    fi
    claim_admin
    register_image
    if pid="$(agent_pid)"; then
        echo "the runner is already up, pid $pid"
    else
        agent_env
        setsid "$runner" >>"$LOCAL/agent.log" 2>&1 &
        echo $! >"$LOCAL/agent.pid"
        wait_for 10 test -f "$LOCAL/agent/credentials.json" ||
            fail "the runner did not enroll, see $LOCAL/agent.log"
    fi
    trap - EXIT
    cat <<REPORT

api   $api
web   $web, log in as admin with the password in $LOCAL/admin
agent $name, log in $LOCAL/agent.log

curl -fsS -H @<(.venv/bin/naos-api sign GET /api/v1/audit --api $api \
    --user admin --password-file $LOCAL/admin) $api/api/v1/audit
REPORT
}

foreground() {
    settings
    build_runner
    agent_env
    exec "$runner"
}

# The cluster belongs to root inside the container, so it is emptied from
# there; the second down drops the network `run` brought back up.
wipe_db() {
    cd "$compose"
    docker compose down
    docker compose run --rm --no-deps -T --entrypoint sh db \
        -c 'find /var/lib/postgresql/data -mindepth 1 -maxdepth 1 -exec rm -rf {} +'
    docker compose down --volumes
}

down() {
    if pid="$(agent_pid)"; then
        kill -- "-$pid" 2>/dev/null || kill "$pid" 2>/dev/null || true
    fi
    rm -f "$LOCAL/agent.pid"
    if [ -f "$env_file" ]; then (wipe_db); fi
}

clean() {
    down
    rm -f "$env_file"
    rm -rf "$LOCAL"
}

case "${1:-kickstart}" in
kickstart) kickstart ;;
runner) foreground ;;
image) settings && register_image ;;
down) down ;;
clean) clean ;;
*) fail "usage: kickstart.sh [kickstart|runner|image|down|clean]" ;;
esac
