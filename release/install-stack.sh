#!/bin/sh
# Installs or upgrades the naos stack of a naos release, or of a naos checkout: compose, its .env, a systemd unit:
#   curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-stack.sh | sh -s -- --help
#   release/install-stack.sh --from-source
set -eu

stamped_release=
stamped_image=
stamped_image_sha256=
stamped_manifest_sha256=
stamped_sandbox=
stamped_sandbox_sha256=
stamped_sandbox_manifest_sha256=

repo="${NAOS_REPO:-oberon-systems/naos}"
unit_name=naos-stack.service
pg_major=18
pg_old=17
# Runs only to dump a cluster of the version before.
pg_old_image=postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73

usage() {
    cat <<EOF
usage: install-stack.sh [install|update|doctor|uninstall] [flags]

Without a command, or with install or update, it installs or upgrades the stack; uninstall removes
all of it. Every value it lacks is asked on the terminal; --yes, or no terminal, takes the defaults.

  --release X.Y.Z             naos release to install (default: the latest)
  --from-source [DIR]         install the checkout in DIR instead of a release: api and web are built
                              here (default: the checkout holding this script)
  --image X.Y.Z               with --from-source: the image release to register (default: the newest)
  --sandbox X.Y.Z             with --from-source: the sandbox image release to register (default: the newest)
  --layout xdg|system         xdg: your home, no sudo; system: /opt/naos
  --bind ADDRESS              address both ports are published on (default 127.0.0.1)
  --expose                    accept a non-loopback --bind: logins then cross the network
  --api-port PORT             api port (default 8080)
  --web-port PORT             web ui port (default 8000)
  --mount-roots DIR[,DIR...]  host directories a Run may mount (default: none)
  --migrate-postgres          move a PostgreSQL 17 database to PostgreSQL 18 without asking; an upgrade
                              needs the move once, and without a terminal it needs this flag
  --systemd | --no-systemd    install the systemd unit (default: yes)
  --linger | --no-linger      keep the user unit running without a login (xdg)
  --yes                       never ask
  --force                     uninstall without asking
EOF
}

fail() {
    echo "install-stack: $*" >&2
    exit 1
}

say() {
    echo "install-stack: $*"
}

need_value() {
    [ "$2" -ge 2 ] || fail "$1 needs a value"
}

latest_release() {
    url="$(curl -fsSLI -o /dev/null -w '%{url_effective}' "https://github.com/$repo/releases/latest")" ||
        fail "cannot reach github.com/$repo"
    case "${url##*/}" in
    [0-9]*.[0-9]*.[0-9]*) printf '%s\n' "${url##*/}" ;;
    *) fail "github.com/$repo has no naos release yet" ;;
    esac
}

# An unstamped copy, or a request for another release, runs that release's own script.
delegate() {
    [ -z "${NAOS_INSTALL_DELEGATED:-}" ] || fail "release $1 does not stamp its installer"
    dir="$(mktemp -d)"
    base="https://github.com/$repo/releases/download/$1"
    curl -fsSL -o "$dir/install-stack.sh" "$base/install-stack.sh" ||
        fail "release $1 has no install-stack.sh"
    curl -fsSL -o "$dir/SHA256SUMS" "$base/SHA256SUMS" || fail "release $1 has no SHA256SUMS"
    (cd "$dir" && grep ' install-stack.sh$' SHA256SUMS | sha256sum -c - >/dev/null) ||
        fail "install-stack.sh of $1 does not match its SHA256SUMS"
    shift
    # A script older than the install and update commands installs without one, and refuses them.
    previous=
    for arg; do
        shift
        case "$previous" in
        --release | --image | --sandbox | --layout | --bind | --api-port | --web-port | --mount-roots) set -- "$@" "$arg" ;;
        *) case "$arg" in install | update) ;; *) set -- "$@" "$arg" ;; esac ;;
        esac
        previous="$arg"
    done
    status=0
    NAOS_INSTALL_DELEGATED=1 sh "$dir/install-stack.sh" "$@" || status=$?
    rm -rf "$dir"
    exit "$status"
}

wanted=
source_mode=
previous=
for arg in "$@"; do
    case "$arg" in -h | --help) usage && exit 0 ;; esac
    [ "$previous" != --release ] || wanted="$arg"
    [ "$arg" != --from-source ] || source_mode=yes
    previous="$arg"
done
for tool in curl sha256sum; do
    command -v "$tool" >/dev/null || fail "$tool is required"
done
[ -z "$source_mode" ] || [ -z "$wanted" ] || fail "--release and --from-source exclude each other"
if [ -z "$source_mode" ]; then
    target="${wanted:-$(latest_release)}"
    [ "$target" = "$stamped_release" ] || delegate "$target" "$@"
fi

command=install
source_dir=''
image=''
sandbox=''
layout=''
bind=''
expose=''
api_port=''
web_port=''
mount_roots=''
mount_roots_given=''
migrate_postgres=''
systemd=''
linger=''
yes=''
force=''
while [ $# -gt 0 ]; do
    case "$1" in
    install | update) command=install ;;
    doctor | uninstall) command="$1" ;;
    --release) need_value "$1" $# && shift ;;
    --from-source)
        case "${2:-}" in
        '' | -* | install | update | doctor | uninstall) ;;
        *) source_dir="$2" && shift ;;
        esac
        ;;
    --image) need_value "$1" $# && image="$2" && shift ;;
    --sandbox) need_value "$1" $# && sandbox="$2" && shift ;;
    --layout) need_value "$1" $# && layout="$2" && shift ;;
    --bind) need_value "$1" $# && bind="$2" && shift ;;
    --expose) expose=yes ;;
    --api-port) need_value "$1" $# && api_port="$2" && shift ;;
    --web-port) need_value "$1" $# && web_port="$2" && shift ;;
    --mount-roots) need_value "$1" $# && mount_roots="$2" && mount_roots_given=1 && shift ;;
    --migrate-postgres) migrate_postgres=yes ;;
    --systemd) systemd=yes ;;
    --no-systemd) systemd=no ;;
    --linger) linger=yes ;;
    --no-linger) linger=no ;;
    --yes) yes=1 ;;
    --force) force=1 ;;
    -h | --help) usage && exit 0 ;;
    *) fail "unknown argument $1, see --help" ;;
    esac
    shift
done

[ -z "$image" ] || [ -n "$source_mode" ] || fail "--image goes with --from-source; a release names its own image"
[ -z "$sandbox" ] || [ -n "$source_mode" ] || fail "--sandbox goes with --from-source; a release names its own"

interactive() {
    [ -z "$yes" ] && (: </dev/tty) 2>/dev/null
}

# ask VAR QUESTION DEFAULT: keeps a value already set, else asks, else takes the default.
ask() {
    eval "current=\${$1}"
    [ -z "$current" ] || return 0
    if interactive; then
        printf '%s [%s]: ' "$2" "$3" >/dev/tty
        read -r answer </dev/tty || answer=
        eval "$1=\${answer:-\$3}"
    else
        eval "$1=\$3"
    fi
}

ask_yes() {
    eval "current=\${$1}"
    [ -z "$current" ] || return 0
    if interactive; then
        printf '%s [Y/n]: ' "$2" >/dev/tty
        read -r answer </dev/tty || answer=
        case "$answer" in [nN]*) eval "$1=no" ;; *) eval "$1=yes" ;; esac
    else
        eval "$1=yes"
    fi
}

xdg_dir="${XDG_CONFIG_HOME:-$HOME/.config}/naos/stack"
xdg_db="${XDG_DATA_HOME:-$HOME/.local/share}/naos/stack"

detect_layout() {
    [ -z "$layout" ] || return 0
    if [ -f /opt/naos/compose.yaml ]; then layout=system; fi
    if [ -f "$xdg_dir/compose.yaml" ]; then layout=xdg; fi
}

choose_layout() {
    detect_layout
    [ -z "$layout" ] || return 0
    interactive || fail "no terminal to choose a layout: pass --layout xdg or --layout system"
    cat >/dev/tty <<EOF
Where should the stack live?
  xdg     $xdg_dir, the database in $xdg_db,
          a systemd user unit; no sudo
  system  /opt/naos, the database in /opt/naos/db, a system unit that runs
          as $(id -un); needs sudo
EOF
    ask layout "layout" xdg
}

paths() {
    case "$layout" in
    xdg)
        dir="$xdg_dir"
        db="$xdg_db"
        unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
        ;;
    system)
        dir=/opt/naos
        db=/opt/naos/db
        unit_dir=/etc/systemd/system
        ;;
    *) fail "--layout is xdg or system, not $layout" ;;
    esac
    env_file="$dir/.env"
}

as_root() {
    if [ "$(id -u)" = 0 ]; then "$@"; else sudo "$@"; fi
}

put() {
    if [ "$layout" = system ]; then as_root "$@"; else "$@"; fi
}

systemctl_unit() {
    if [ "$layout" = system ]; then as_root systemctl "$@"; else systemctl --user "$@"; fi
}

setting() {
    [ -f "$env_file" ] || return 0
    sed -n "s/^$1=//p" "$env_file"
}

# Takes "/a, /b/" and prints ["/a","/b"]; a path the api would refuse fails here, before anything is installed.
mount_roots_json() {
    json=
    set -f
    old_ifs="$IFS"
    IFS=,
    for raw in $1; do
        root="$(printf '%s' "$raw" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
        [ -n "$root" ] || continue
        root="${root%/}"
        case "$root" in
        '' | [!/]* | *//* | */./* | */. | */../* | */.. | *[\"\\]* | *[[:cntrl:]]*)
            fail "mount root '$raw' must be an absolute, normalized path other than /"
            ;;
        esac
        json="${json:+$json,}\"$root\""
    done
    IFS="$old_ifs"
    set +f
    printf '[%s]\n' "$json"
}

store_mount_roots() {
    [ "$(setting NAOS_ALLOWED_MOUNT_ROOTS)" != "$roots_json" ] || return 0
    if grep -q '^NAOS_ALLOWED_MOUNT_ROOTS=' "$env_file"; then
        escaped="$(printf '%s' "$roots_json" | sed 's/[&|\\]/\\&/g')"
        sed -i "s|^NAOS_ALLOWED_MOUNT_ROOTS=.*|NAOS_ALLOWED_MOUNT_ROOTS=$escaped|" "$env_file"
    else
        echo "NAOS_ALLOWED_MOUNT_ROOTS=$roots_json" >>"$env_file"
    fi
    say "set NAOS_ALLOWED_MOUNT_ROOTS=$roots_json in $env_file"
}

# The web ui answers only what it lists, and a .env of an older release lists one loopback address.
store_allowed_hosts() {
    case "$bind" in
    127.* | localhost) ;;
    *) return 0 ;;
    esac
    hosts="$(setting NAOS_WEB_ALLOWED_HOSTS)"
    case "$hosts" in
    '') hosts='["127.0.0.0/8", "localhost"]' ;;
    *'"127.0.0.0/8"'* | *'"*"'*) return 0 ;;
    '[]') hosts='["127.0.0.0/8"]' ;;
    '['*']') hosts="${hosts%]}, \"127.0.0.0/8\"]" ;;
    *)
        say "add \"127.0.0.0/8\" to NAOS_WEB_ALLOWED_HOSTS in $env_file, or the web ui may refuse $bind"
        return 0
        ;;
    esac
    if grep -q '^NAOS_WEB_ALLOWED_HOSTS=' "$env_file"; then
        escaped="$(printf '%s' "$hosts" | sed 's/[&|\\]/\\&/g')"
        sed -i "s|^NAOS_WEB_ALLOWED_HOSTS=.*|NAOS_WEB_ALLOWED_HOSTS=$escaped|" "$env_file"
    else
        echo "NAOS_WEB_ALLOWED_HOSTS=$hosts" >>"$env_file"
    fi
    say "set NAOS_WEB_ALLOWED_HOSTS=$hosts in $env_file"
}

master_key() {
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n'
}
token() {
    head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n'
}

digest() {
    sha256sum "$1" | cut -d' ' -f1
}

problems=

problem() {
    problems="$problems
  - $1
    fix: $2"
}

port_free() {
    ! ss -Hltn "sport = :$1" 2>/dev/null | grep -q .
}

stack_up() {
    [ -f "$dir/compose.yaml" ] && (cd "$dir" && docker compose ps -q 2>/dev/null | grep -q .)
}

doctor() {
    problems=
    [ "$(id -u)" != 0 ] ||
        problem "running as root; the stack runs as a user in the docker group" "run the installer as that user, sudo is used where needed"
    if ! command -v docker >/dev/null; then
        problem "no docker" "install Docker Engine: https://docs.docker.com/engine/install/"
    elif ! docker info >/dev/null 2>&1; then
        problem "the docker daemon does not answer $(id -un)" "start docker and add $(id -un) to the docker group"
    else
        compose="$(docker compose version --short 2>/dev/null || true)"
        [ "${compose%%.*}" -ge 2 ] 2>/dev/null ||
            problem "no docker compose v2" "install the docker compose plugin"
    fi
    command -v ss >/dev/null || problem "no ss" "install iproute2"
    if ! stack_up; then
        for port in "$api_port" "$web_port"; do
            port_free "$port" || problem "port $port is taken" "free it or pass --api-port / --web-port"
        done
    fi
    parent="$dir"
    while [ ! -d "$parent" ]; do parent="$(dirname "$parent")"; done
    if [ "$layout" = system ] && [ "$(id -u)" != 0 ]; then
        command -v sudo >/dev/null || problem "the system layout needs sudo" "install sudo or use --layout xdg"
    elif [ ! -w "$parent" ]; then
        problem "$parent is not writable" "pick another --layout"
    fi
    free="$(df -Pk "$parent" | awk 'NR == 2 { print $4 }')"
    [ "${free:-0}" -ge 5242880 ] || problem "less than 5 GiB free under $parent" "free some disk space"
    if [ -f "$env_file" ]; then
        file="$dir/secrets/enrollment"
        if [ ! -f "$file" ] || [ "$(setting NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256)" != "$(digest "$file")" ]; then
            problem "$env_file holds a NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256 that $file does not match" "restore $file, or remove $env_file and $db"
        fi
    elif [ -n "$(ls -A "$db" 2>/dev/null)" ]; then
        problem "$db holds a database but $env_file is gone" "restore $env_file, or remove $db"
    fi
    if [ -n "$problems" ]; then
        echo "install-stack: doctor found problems:$problems" >&2
        return 1
    fi
    say "doctor: the host can run the stack"
}

# The cluster sits below $db in a directory of its own user, who has to pass through $db.
make_dirs() {
    put install -d -m 0755 -o "$(id -un)" -g "$(id -gn)" "$dir"
    [ -d "$db" ] || put install -d -m 0711 -o "$(id -un)" -g "$(id -gn)" "$db"
    [ ! -O "$db" ] || chmod 0711 "$db"
}

# An upgrade cut off half way left the new compose.yaml here, and the version before in .prev.
save_previous() {
    [ -f "$dir/compose.yaml" ] || return 0
    [ "$db_version" != "$pg_old" ] || ! grep -q "image: postgres:$pg_major" "$dir/compose.yaml" ||
        [ ! -f "$dir/compose.yaml.prev" ] || return 0
    cp "$dir/compose.yaml" "$dir/compose.yaml.prev"
}

# The checkout, and the label of what it holds: a tree with uncommitted changes is no commit.
local_source() {
    command -v git >/dev/null || fail "git is required with --from-source"
    source_dir="${source_dir:-$(dirname "$0")/..}"
    source_dir="$(cd "$source_dir" 2>/dev/null && git rev-parse --show-toplevel 2>/dev/null)" ||
        fail "--from-source needs a naos checkout"
    { [ -f "$source_dir/docker/compose.yaml" ] && [ -f "$source_dir/docker/api/Dockerfile" ]; } ||
        fail "$source_dir is not a naos checkout"
    label="local-$(git -C "$source_dir" rev-parse --short HEAD)"
    [ -z "$(git -C "$source_dir" status --porcelain)" ] || label="$label-dirty"
    stamped_release="$label"
}

newest_release() {
    curl -fsSL "https://api.github.com/repos/$repo/releases?per_page=100" |
        sed -n "s/.*\"tag_name\": *\"$1-\\([0-9][0-9.]*\\)\".*/\\1/p" | sort -V | tail -n 1
}

# A release stamps the sums of its image; a checkout reads them from the image release.
image_sums() {
    stamped_image="${image:-$(newest_release image)}" || fail "cannot list the releases of github.com/$repo"
    [ -n "$stamped_image" ] || fail "github.com/$repo has no image release yet"
    sums="$(curl -fsSL "https://github.com/$repo/releases/download/image-$stamped_image/SHA256SUMS")" ||
        fail "image release $stamped_image has no SHA256SUMS"
    stamped_image_sha256="$(printf '%s\n' "$sums" | awk -v f="naos-agents-$stamped_image.qcow2" '$2 == f { print $1 }')"
    stamped_manifest_sha256="$(printf '%s\n' "$sums" | awk -v f="naos-agents-$stamped_image.json" '$2 == f { print $1 }')"
    [ -n "$stamped_image_sha256" ] || fail "image release $stamped_image lists no naos-agents-$stamped_image.qcow2"
}

# A checkout before the first sandbox release registers none; a Run can still use agents.
sandbox_sums() {
    stamped_sandbox="${sandbox:-$(newest_release sandbox)}" || fail "cannot list the releases of github.com/$repo"
    if [ -z "$stamped_sandbox" ]; then
        say "github.com/$repo has no sandbox release yet, so no sandbox image is registered"
        return 0
    fi
    sums="$(curl -fsSL "https://github.com/$repo/releases/download/sandbox-$stamped_sandbox/SHA256SUMS")" ||
        fail "sandbox release $stamped_sandbox has no SHA256SUMS"
    stamped_sandbox_sha256="$(printf '%s\n' "$sums" | awk -v f="naos-sandbox-$stamped_sandbox.qcow2" '$2 == f { print $1 }')"
    stamped_sandbox_manifest_sha256="$(printf '%s\n' "$sums" | awk -v f="naos-sandbox-$stamped_sandbox.json" '$2 == f { print $1 }')"
    { [ -n "$stamped_sandbox_sha256" ] && [ -n "$stamped_sandbox_manifest_sha256" ]; } ||
        fail "sandbox release $stamped_sandbox lists no naos-sandbox-$stamped_sandbox.qcow2 and .json"
}

build_local() {
    make_dirs
    for part in api web; do
        say "building naos-$part:$label from $source_dir"
        docker build -q -f "$source_dir/docker/$part/Dockerfile" -t "naos-$part:$label" "$source_dir" >/dev/null ||
            fail "could not build naos-$part from $source_dir"
    done
    save_previous
    sed -e "s|\${NAOS_API_IMAGE[^}]*}|naos-api:$label|" -e "s|\${NAOS_WEB_IMAGE[^}]*}|naos-web:$label|" \
        "$source_dir/docker/compose.yaml" >"$dir/compose.yaml.new"
    { grep -q "naos-api:$label" "$dir/compose.yaml.new" && grep -q "naos-web:$label" "$dir/compose.yaml.new"; } ||
        fail "$source_dir/docker/compose.yaml names no NAOS_API_IMAGE or NAOS_WEB_IMAGE"
    mv "$dir/compose.yaml.new" "$dir/compose.yaml"
    cp "$source_dir/docker/.env.example" "$dir/.env.example"
}

fetch() {
    tmp="$(mktemp -d)"
    base="https://github.com/$repo/releases/download/$stamped_release"
    for file in compose.yaml env.example SHA256SUMS; do
        curl -fsSL -o "$tmp/$file" "$base/$file" || fail "cannot download $file of $stamped_release"
    done
    (cd "$tmp" && grep -E ' (compose\.yaml|env\.example)$' SHA256SUMS | sha256sum -c - >/dev/null) ||
        fail "the files of $stamped_release do not match their SHA256SUMS"
    make_dirs
    save_previous
    cp "$tmp/compose.yaml" "$dir/compose.yaml"
    cp "$tmp/env.example" "$dir/.env.example"
    rm -rf "$tmp"
}

# The password is written by shell builtins, so it never sits on a command line.
with_password() {
    while IFS= read -r line; do
        case "$line" in
        NAOS_DB_PASSWORD=*) printf 'NAOS_DB_PASSWORD=%s\n' "$1" ;;
        NAOS_MASTER_KEYS=*) printf 'NAOS_MASTER_KEYS={"k1":"%s"}\n' "$2" ;;
        NAOS_MASTER_KID=*) printf 'NAOS_MASTER_KID=k1\n' ;;
        *) printf '%s\n' "$line" ;;
        esac
    done
}

write_env() {
    [ ! -f "$env_file" ] || return 0
    secrets="$dir/secrets"
    install -d -m 0700 "$secrets"
    (umask 077 && token >"$secrets/enrollment")
    rm -f "$env_file.new"
    (umask 077 && sed -e "s|^NAOS_BIND=.*|NAOS_BIND=$bind|" \
        -e "s|^NAOS_API_PORT=.*|NAOS_API_PORT=$api_port|" \
        -e "s|^NAOS_WEB_PORT=.*|NAOS_WEB_PORT=$web_port|" \
        -e "s|^NAOS_DB_DATA=.*|NAOS_DB_DATA=$db|" \
        -e "s|^NAOS_DATABASE_AUTO_MIGRATE=.*|NAOS_DATABASE_AUTO_MIGRATE=true|" \
        -e "s|^NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256=.*|NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256=$(digest "$secrets/enrollment")|" \
        -e "s|^NAOS_WEB_API_BASE_URL=.*|NAOS_WEB_API_BASE_URL=http://$host:$api_port|" \
        "$dir/.env.example" | with_password "$(token)" "$(master_key)" >"$env_file.new")
    mv "$env_file.new" "$env_file"
    fresh=yes
    say "wrote $env_file and the enrollment token in $secrets"
}

# Releases before per-person logins kept a shared operator token; people log in by name now.
drop_operator_token() {
    grep -q '^NAOS_OPERATOR_TOKEN_SHA256=\|^NAOS_WEB_OPERATOR_TOKEN_FILE=' "$env_file" || return 0
    rm -f "$env_file.new"
    (umask 077 && grep -v '^NAOS_OPERATOR_TOKEN_SHA256=\|^NAOS_WEB_OPERATOR_TOKEN_FILE=' "$env_file" >"$env_file.new")
    mv "$env_file.new" "$env_file"
    rm -f "$dir/secrets/operator" "$dir/secrets/.operator.header"
    say "removed the shared operator token: log in to the web ui by name, admin to begin with"
}

# Without its key a stored secret is lost, so a key is made once and never replaced. The random
# id tells it from any other; shell builtins write it, so it never sits on a command line.
store_secret_key() {
    [ -z "$(setting NAOS_SECRET_KEYS)" ] || return 0
    kid="k$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
    rm -f "$env_file.new"
    (umask 077 && {
        sed -E '/^NAOS_SECRET_(KEYS|KID)=/d' "$env_file" &&
            printf '\nNAOS_SECRET_KEYS={"%s":"%s"}\nNAOS_SECRET_KID=%s\n' "$kid" "$(master_key)" "$kid"
    } >"$env_file.new") || fail "cannot write the secret key to $env_file"
    mv "$env_file.new" "$env_file"
    say "added the key that encrypts the stored secrets to $env_file"
}

compose() {
    (cd "$dir" && docker compose "$@")
}

# Runs a script as root on the files of the database, at /db: only the container may read them.
db_files() {
    files_image="$(sed -n 's/^ *image: \(postgres:[^ ]*\)$/\1/p' "$dir/compose.yaml")"
    (cd "$dir" && docker run --rm --network none -v "$db_data:/db" --entrypoint sh "${files_image:-$pg_old_image}" -euc "$1")
}

# Reads the version, the size and the free space of the cluster before anything changes.
inspect_database() {
    db_data="$(setting NAOS_DB_DATA)"
    db_data="${db_data:-naos_db}"
    # shellcheck disable=SC2016  # the container expands its own variables
    facts="$(db_files 'if [ -s /db/'"$pg_major"'/docker/PG_VERSION ]; then
            cat /db/'"$pg_major"'/docker/PG_VERSION
        elif [ -s /db/PG_VERSION ]; then
            echo "$(cat /db/PG_VERSION) $(du -sk /db/base | cut -f1) $(df -Pk /db | tail -n 1 | tr -s " " | cut -d" " -f4)"
        fi')" || fail "cannot read the database in $db_data"
    # shellcheck disable=SC2086  # three words
    set -- $facts
    db_version="${1:-}"
    db_kib="${2:-0}"
    db_free="${3:-0}"
}

# From the size alone: a gigabyte took a little over a minute on an SSD when this was measured.
migration_minutes() {
    low=$((db_kib / 1048576))
    [ "$low" -ge 1 ] || low=1
    high=$((2 + db_kib / 524288))
    printf '%s to %s minutes' "$low" "$high"
}

offer_postgres_migration() {
    case "$db_version" in
    '' | "$pg_major") return 0 ;;
    "$pg_old") ;;
    *) fail "the database is PostgreSQL $db_version; this release moves only $pg_old to $pg_major" ;;
    esac
    size="$((db_kib / 1024)) MiB"
    # The copy and the dump each take up to the size of the database.
    need=$((db_kib * 2 + 1048576))
    [ "$db_free" -ge "$need" ] ||
        fail "the move to PostgreSQL $pg_major needs $((need / 1024)) MiB free next to the database, $((db_free / 1024)) MiB are; nothing was changed"
    [ "$(df -Pk "$dir" | awk 'NR == 2 { print $4 }')" -ge "$db_kib" ] ||
        fail "the backup of the database needs $size free in $dir; nothing was changed"
    plan="PostgreSQL $pg_old to $pg_major: the database is $size, so the move takes about $(migration_minutes), and the stack is down meanwhile"
    if [ -z "$migrate_postgres" ]; then
        interactive ||
            fail "this release needs the database moved from $plan. Pass --migrate-postgres to do it; nothing was changed"
        say "this release needs the database moved from $plan"
        ask_yes migrate_postgres "move the database now, in about $(migration_minutes)?"
        [ "$migrate_postgres" = yes ] || fail "the database was not moved and nothing was changed"
    else
        say "moving the database from $plan"
    fi
    migrating=yes
}

# server NAME IMAGE ARGS...: a throwaway server without a network, waited for until it answers.
server() {
    name="$1"
    server_image="$2"
    shift 2
    docker rm -fv "$name" >/dev/null 2>&1 || true
    db_user="$(setting NAOS_DB_USER)"
    db_name="$(setting NAOS_DB_NAME)"
    (cd "$dir" && POSTGRES_PASSWORD="$(setting NAOS_DB_PASSWORD)" docker run -d --name "$name" --network none \
        -e POSTGRES_PASSWORD -e POSTGRES_USER="${db_user:-naos}" -e POSTGRES_DB="${db_name:-naos}" \
        "$@" "$server_image" >/dev/null) || return 1
    seconds=300
    # Over TCP: while the image sets a cluster up, its server listens on the socket alone.
    until docker exec "$name" pg_isready -q -h 127.0.0.1 >/dev/null 2>&1; do
        seconds=$((seconds - 1))
        if [ "$seconds" -le 0 ] || [ "$(docker inspect -f '{{.State.Running}}' "$name")" != true ]; then
            docker logs --tail 20 "$name" >&2
            return 1
        fi
        sleep 1
    done
}

stop_server() {
    docker stop -t 300 "$1" >/dev/null && docker rm -v "$1" >/dev/null
}

sql() {
    # shellcheck disable=SC2016  # the container expands its own variables
    docker exec -i "$1" sh -c 'psql -X -q -At -v ON_ERROR_STOP=1 --single-transaction -U "$POSTGRES_USER" "$POSTGRES_DB"'
}

row_counts() {
    sql "$1" <<'EOF'
SELECT format('SELECT %L, count(*) FROM %I.%I', schemaname || '.' || tablename, schemaname, tablename)
FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1 \gexec
EOF
}

# The old files are only read: the copy grows in $pg_major.new and gets its name once it is whole.
move_database() {
    compose stop && db_files "rm -rf /db/$pg_major.new" || return 1
    say "reading the PostgreSQL $pg_old database"
    server naos-db-old "$pg_old_image" -v "$db_data:/var/lib/postgresql/data" &&
        backup_database docker exec naos-db-old && before="$(row_counts naos-db-old)" &&
        stop_server naos-db-old || return 1
    say "loading it into PostgreSQL $pg_major"
    new_image="$(sed -n 's/^ *image: \(postgres:[^ ]*\)$/\1/p' "$dir/compose.yaml")"
    server naos-db-new "$new_image" -v "$db_data:/db" -e PGDATA="/db/$pg_major.new/docker" &&
        sql naos-db-new <"$backup" >/dev/null && echo ANALYZE | sql naos-db-new &&
        after="$(row_counts naos-db-new)" && stop_server naos-db-new || return 1
    if [ "$before" != "$after" ]; then
        say "the copy does not hold the rows of the original"
        return 1
    fi
    db_files "rm -rf /db/$pg_major && mv /db/$pg_major.new /db/$pg_major && sync" || return 1
    say "every table holds as many rows as before"
}

# Only once the new version answers: until then the way back needs the old files where they were.
keep_old_files() {
    db_files "mkdir -p /db/$pg_old/docker
        find /db -mindepth 1 -maxdepth 1 ! -name $pg_old ! -name $pg_major -exec mv {} /db/$pg_old/docker/ \;" ||
        { say "the files of PostgreSQL $pg_old are still next to the new ones in $db_data" && return 0; }
    say "the PostgreSQL $pg_old files are kept in $db_data/$pg_old; once you checked the stack, remove them with:
  cd $dir && docker compose exec db rm -rf /var/lib/postgresql/$pg_old"
}

# backup_database COMMAND...: the command runs its arguments in the container of the database.
backup_database() {
    install -d -m 0700 "$dir/backups" || return 1
    backup="$dir/backups/naos-$(date -u +%Y%m%dT%H%M%SZ).sql"
    # shellcheck disable=SC2016  # the container expands its own variables
    if (umask 077 && "$@" sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' </dev/null >"$backup.part") &&
        tail -n 10 "$backup.part" | grep -q 'PostgreSQL database dump complete'; then
        mv "$backup.part" "$backup"
        say "saved the database to $backup"
        return 0
    fi
    rm -f "$backup.part"
    say "could not back up the database"
    return 1
}

# The old api must not read or write values the migration changed, so it stops first.
# Without its own stdin docker would take the rest of a script that `curl | sh` pipes in.
upgrade_database() {
    trap restore_previous INT TERM HUP
    if [ -n "$migrating" ]; then
        move_database && compose up -d --wait db
    else
        compose stop web api && compose up -d --wait db && backup_database compose exec -T db
    fi && compose run --rm api naos-api migrate </dev/null && {
        trap - INT TERM HUP
        return 0
    }
    restore_previous
}

restore_previous() {
    trap '' INT TERM HUP
    say "starting the previous version again"
    if [ -n "$migrating" ]; then
        docker rm -fv naos-db-old naos-db-new >/dev/null 2>&1 || true
        compose stop || true
        db_files "rm -rf /db/$pg_major.new /db/$pg_major" ||
            fail "cannot remove the unfinished copy $pg_major from $db_data; remove it, then run the installer again"
    fi
    cp "$dir/compose.yaml.prev" "$dir/compose.yaml"
    compose up -d --wait || say "it did not start, see: cd $dir && docker compose logs"
    fail "the upgrade stopped before the new version started"
}

linger_on() {
    loginctl show-user "$(id -un)" -p Linger 2>/dev/null | grep -qx Linger=yes
}

install_unit() {
    docker_bin="$(command -v docker)"
    if [ "$layout" = system ]; then
        head="After=docker.service network-online.target
Requires=docker.service"
        user_line="User=$(id -un)"
        wait_line=
        target=multi-user.target
    else
        head=
        user_line=
        wait_line="ExecStartPre=/bin/sh -c 'until $docker_bin info >/dev/null 2>&1; do sleep 2; done'"
        target=default.target
    fi
    unit="$(mktemp)"
    cat >"$unit" <<EOF
[Unit]
Description=naos stack
$head

[Service]
Type=oneshot
RemainAfterExit=yes
$user_line
WorkingDirectory=$dir
$wait_line
ExecStart=$docker_bin compose up -d --wait
ExecStop=$docker_bin compose down
TimeoutStartSec=300

[Install]
WantedBy=$target
EOF
    put install -d -m 0755 "$unit_dir"
    put install -m 0644 "$unit" "$unit_dir/$unit_name"
    rm -f "$unit"
    systemctl_unit daemon-reload
    systemctl_unit enable "$unit_name" >/dev/null 2>&1
}

start() {
    if [ "$systemd" = yes ]; then
        systemctl_unit restart "$unit_name"
    else
        compose up -d --wait
    fi
}

# The manifest names the agents the image holds; an image release older than it registers without.
# naos-api in the api container writes it, audited as the system: the installer holds no login.
register_image() {
    base="https://github.com/$repo/releases/download/image-$stamped_image"
    manifest=
    if [ -n "$stamped_manifest_sha256" ]; then
        tmp="$(mktemp -d)"
        file="naos-agents-$stamped_image.json"
        curl -fsSL -o "$tmp/$file" "$base/$file" || fail "cannot download $file"
        (cd "$tmp" && printf '%s  %s\n' "$stamped_manifest_sha256" "$file" | sha256sum -c - >/dev/null) ||
            fail "$file does not match the checksum of image release $stamped_image"
        manifest=", \"manifest\": $(cat "$tmp/$file")"
        rm -rf "$tmp"
    else
        say "image release $stamped_image has no agents manifest, so the image states no agents"
    fi
    body="{\"id\": \"naos-agents-$stamped_image\", \"version\": \"$stamped_image\", \"digest\": \"sha256:$stamped_image_sha256\", \"url\": \"$base/naos-agents-$stamped_image.qcow2\"$manifest}"
    printf '%s' "$body" | compose exec -T api naos-api register-image --body - ||
        fail "could not register image $stamped_image"
}

# The manifest tags it a sandbox image; without it the api would take it for an agent image.
register_sandbox() {
    [ -n "$stamped_sandbox" ] || return 0
    base="https://github.com/$repo/releases/download/sandbox-$stamped_sandbox"
    tmp="$(mktemp -d)"
    file="naos-sandbox-$stamped_sandbox.json"
    curl -fsSL -o "$tmp/$file" "$base/$file" || fail "cannot download $file"
    (cd "$tmp" && printf '%s  %s\n' "$stamped_sandbox_manifest_sha256" "$file" | sha256sum -c - >/dev/null) ||
        fail "$file does not match the checksum of sandbox release $stamped_sandbox"
    body="{\"id\": \"naos-sandbox-$stamped_sandbox\", \"version\": \"$stamped_sandbox\", \"digest\": \"sha256:$stamped_sandbox_sha256\", \"url\": \"$base/naos-sandbox-$stamped_sandbox.qcow2\", \"manifest\": $(cat "$tmp/$file")}"
    rm -rf "$tmp"
    printf '%s' "$body" | compose exec -T api naos-api register-image --body - ||
        fail "could not register sandbox image $stamped_sandbox"
}

wait_healthy() {
    seconds=60
    until curl -fs -o /dev/null "$api/healthz"; do
        seconds=$((seconds - 1))
        [ "$seconds" -gt 0 ] || fail "the api did not answer at $api/healthz, see: cd $dir && docker compose logs api"
        sleep 1
    done
}

confirm() {
    [ -z "$force" ] || return 0
    interactive || fail "no terminal to confirm: pass --force"
    printf '%s\nremove all of it? [y/N]: ' "$1" >/dev/tty
    read -r answer </dev/tty || answer=
    case "$answer" in [yY]*) ;; *) fail "nothing removed" ;; esac
}

# The database files belong to the postgres user of the container, so the container
# empties the directory; sudo is the fallback when it cannot.
uninstall() {
    detect_layout
    [ -n "$layout" ] || { say "no stack is installed" && return 0; }
    paths
    enabled_linger=
    [ ! -f "$dir/linger-enabled" ] || enabled_linger=yes
    confirm "This removes the naos stack: its containers, volumes and images, $unit_name,
$dir with .env, the tokens and the database backups, and the database in $db."
    if [ -f "$unit_dir/$unit_name" ]; then
        systemctl_unit disable --now "$unit_name" >/dev/null 2>&1 || true
        put rm -f "$unit_dir/$unit_name"
        systemctl_unit daemon-reload
    fi
    if [ -f "$dir/compose.yaml" ]; then
        compose down --remove-orphans || true
        if [ -d "$db" ]; then
            compose run --rm --no-deps -T --entrypoint find db /var/lib/postgresql -mindepth 1 -delete \
                </dev/null 2>/dev/null ||
                true
        fi
        compose down --volumes --rmi all --remove-orphans || true
    fi
    put rm -rf "$db" 2>/dev/null || as_root rm -rf "$db"
    put rm -rf "$dir/compose.yaml" "$dir/compose.yaml.prev" "$dir/.env" "$dir/.env.example" "$dir/secrets" \
        "$dir/linger-enabled" "$dir/backups"
    put rmdir "$dir" 2>/dev/null || true
    [ "$layout" = system ] || rmdir "${dir%/*}" "${db%/*}" 2>/dev/null || true
    say "removed the stack"
    [ -z "$enabled_linger" ] || ! linger_on ||
        say "the installer turned linger on and it stays on; turn it off with: loginctl disable-linger"
}

if [ "$command" = uninstall ]; then
    uninstall
    exit 0
fi

if [ "$command" = doctor ]; then
    detect_layout
    [ -n "$layout" ] || layout=xdg
    paths
    api_port="${api_port:-$(setting NAOS_API_PORT)}"
    web_port="${web_port:-$(setting NAOS_WEB_PORT)}"
    api_port="${api_port:-8080}"
    web_port="${web_port:-8000}"
    doctor
    exit
fi

say "every question has a flag, --help lists them"
if [ -n "$source_mode" ]; then
    local_source
    image_sums
    sandbox_sums
fi
choose_layout
paths
other="$xdg_dir"
[ "$layout" = xdg ] && other=/opt/naos
# Both layouts are one compose project, so a second stack would take over the first.
[ ! -f "$other/compose.yaml" ] || fail "a stack is already installed in $other; uninstall it first"
upgrade=
[ ! -f "$env_file" ] || upgrade=yes
case "$(setting NAOS_DB_HOST)" in
'' | db) ;;
*) [ -z "$upgrade" ] || fail "the database is not the stack's own, so it cannot be backed up here; upgrade by hand: docker/README.md" ;;
esac
bind="${bind:-$(setting NAOS_BIND)}"
api_port="${api_port:-$(setting NAOS_API_PORT)}"
web_port="${web_port:-$(setting NAOS_WEB_PORT)}"
ask bind "address to publish the ports on" 127.0.0.1
ask api_port "api port" 8080
ask web_port "web ui port" 8000
case "$bind" in
127.* | ::1 | localhost) ;;
*)
    if [ -z "$expose" ] && interactive; then
        printf '%s [y/N]: ' "logins to the web ui would cross the network; publish it on $bind behind a TLS proxy?" >/dev/tty
        read -r answer </dev/tty || answer=
        case "$answer" in [yY]*) expose=yes ;; esac
    fi
    [ -n "$expose" ] || fail "--bind $bind publishes the web ui and its logins beyond this host; pass --expose once a TLS proxy sits in front of it"
    say "set NAOS_WEB_ALLOWED_HOSTS in $env_file to the proxy's host name"
    ;;
esac
roots_json="$(setting NAOS_ALLOWED_MOUNT_ROOTS)"
if [ -z "$mount_roots_given" ] && [ "${roots_json:-[]}" = "[]" ]; then
    ask mount_roots "host directories a Run may mount, comma-separated" ""
    if [ -z "$mount_roots" ] && interactive; then
        echo "WARNING: no mount roots, so no Run can mount a workspace until NAOS_ALLOWED_MOUNT_ROOTS is set" >/dev/tty
    fi
    mount_roots_given=1
fi
if [ -n "$mount_roots_given" ]; then
    roots_json="$(mount_roots_json "$mount_roots")"
fi
if command -v systemctl >/dev/null; then
    ask_yes systemd "install the systemd unit?"
else
    systemd="${systemd:-no}"
fi
case "$bind" in
0.0.0.0 | ::) host=127.0.0.1 ;;
*) host="$bind" ;;
esac
api="http://$host:$api_port"

doctor || exit 1

db_version=
migrating=
if [ -n "$upgrade" ]; then
    inspect_database
    offer_postgres_migration
fi

if [ -n "$source_mode" ]; then
    build_local
else
    fetch
fi
write_env
drop_operator_token
store_mount_roots
store_allowed_hosts
store_secret_key
services=
[ -z "$source_mode" ] || services="db cache"
# shellcheck disable=SC2086  # no word, or two
compose pull --quiet $services || {
    [ -z "$upgrade" ] || cp "$dir/compose.yaml.prev" "$dir/compose.yaml"
    fail "cannot pull the images"
}
if [ -n "$upgrade" ]; then
    upgrade_database
fi
[ "$systemd" != yes ] || install_unit
start
wait_healthy
[ -z "$migrating" ] || keep_old_files
register_image
register_sandbox

if [ "$systemd" = yes ] && [ "$layout" = xdg ] && ! linger_on; then
    ask_yes linger "keep the stack running after you log out (loginctl enable-linger)?"
    if [ "$linger" = yes ]; then
        if loginctl enable-linger "$(id -un)" 2>/dev/null || as_root loginctl enable-linger "$(id -un)"; then
            # Linger is per user, so uninstall mentions it only when this script turned it on.
            : >"$dir/linger-enabled"
        else
            say "could not enable linger, run: sudo loginctl enable-linger $(id -un)"
        fi
    fi
fi

cat <<EOF

naos $stamped_release is up.

  web       http://$host:$web_port
  api       $api
  settings  $env_file
  tokens    $dir/secrets/enrollment (runner enrollment)
  mounts    $roots_json

Install a runner on this host with:

EOF
if [ -n "$source_mode" ]; then
    echo "  $source_dir/release/install-runner.sh --from-source $source_dir \\"
else
    echo "  curl -fsSL https://github.com/$repo/releases/download/$stamped_release/install-runner.sh | sh -s -- \\"
fi
echo "    --api-url $api --enrollment-token-file $dir/secrets/enrollment"

[ -z "${fresh:-}" ] || say "log in to the web ui as admin with the password admin: it asks for a new one before anything else"
say "keep a copy of NAOS_SECRET_KEYS from $env_file apart from the database: without it the stored secrets are lost"
# The version before kept secrets as plain text, and so does the backup of its database.
if [ -n "$upgrade" ] && ! grep -q NAOS_SECRET_KEYS "$dir/compose.yaml.prev"; then
    echo "WARNING: $backup holds every secret as plain text: check the stack, delete the file, then rotate every secret" >&2
fi

if [ "$roots_json" = "[]" ]; then
    cat >&2 <<EOF

WARNING: no mount roots are set, so no Run can mount anything: a Run with a
workspace fails with "host path ... is outside the allowed mount roots".
Run this installer again with --mount-roots DIR[,DIR...], or set
NAOS_ALLOWED_MOUNT_ROOTS in $env_file and restart the stack.
EOF
fi
