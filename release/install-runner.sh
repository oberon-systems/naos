#!/bin/sh
# Installs the naos runner of a naos release, or of a naos checkout, and its systemd unit:
#   curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-runner.sh | sh -s -- --help
#   release/install-runner.sh --from-source
set -eu

stamped_release=
stamped_runner=
stamped_runner_sha256=

repo="${NAOS_REPO:-oberon-systems/naos}"
docs="https://github.com/$repo/blob/main/docs/host"
unit_name=naos-runner.service

usage() {
    cat <<EOF
usage: install-runner.sh [install|update|doctor|uninstall] [flags]

Without a command, or with install or update, it installs or upgrades the runner; uninstall removes
all of it. Every value it lacks is asked on the terminal; --yes, or no terminal, turns a missing
value into an error.

  --release X.Y.Z             naos release to install (default: the latest)
  --from-source [DIR]         build and install the runner of the checkout in DIR instead of a release
                              (default: the checkout holding this script; needs cargo)
  --layout xdg|system         xdg: your home, no sudo; system: /opt/naos/runner
  --api-url URL               naos api the runner leases from
  --name NAME                 runner name (default: the host name)
  --enrollment-token-file F   file holding the enrollment token
  --capacity N                Runs at once (default 1)
  --zone ZONE                 zone label
  --labels A,B                labels
  --web-url URL               the naos web ui, which no Run may reach as an MCP server
  --allowed-unsecured-connections IP:PORT,...
                              plain http MCP servers off this host the runner may reach
  --systemd | --no-systemd    install the systemd unit (default: yes)
  --linger | --no-linger      keep the user unit running without a login (xdg)
  --yes                       never ask
  --force                     uninstall without asking
EOF
}

fail() {
    echo "install-runner: $*" >&2
    exit 1
}

say() {
    echo "install-runner: $*"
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
    curl -fsSL -o "$dir/install-runner.sh" "$base/install-runner.sh" ||
        fail "release $1 has no install-runner.sh"
    curl -fsSL -o "$dir/SHA256SUMS" "$base/SHA256SUMS" || fail "release $1 has no SHA256SUMS"
    (cd "$dir" && grep ' install-runner.sh$' SHA256SUMS | sha256sum -c - >/dev/null) ||
        fail "install-runner.sh of $1 does not match its SHA256SUMS"
    shift
    # A script older than the install and update commands installs without one, and refuses them.
    previous=
    for arg; do
        shift
        case "$previous" in
        --release | --layout | --api-url | --name | --enrollment-token-file | --capacity | --zone | --labels | --web-url | --allowed-unsecured-connections) set -- "$@" "$arg" ;;
        *) case "$arg" in install | update) ;; *) set -- "$@" "$arg" ;; esac ;;
        esac
        previous="$arg"
    done
    status=0
    NAOS_INSTALL_DELEGATED=1 sh "$dir/install-runner.sh" "$@" || status=$?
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
layout=''
api_url=''
name=''
token_file=''
capacity=''
zone=''
labels=''
web_url=''
unsecured=''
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
    --layout) need_value "$1" $# && layout="$2" && shift ;;
    --api-url) need_value "$1" $# && api_url="$2" && shift ;;
    --name) need_value "$1" $# && name="$2" && shift ;;
    --enrollment-token-file) need_value "$1" $# && token_file="$2" && shift ;;
    --capacity) need_value "$1" $# && capacity="$2" && shift ;;
    --zone) need_value "$1" $# && zone="$2" && shift ;;
    --labels) need_value "$1" $# && labels="$2" && shift ;;
    --web-url) need_value "$1" $# && web_url="$2" && shift ;;
    --allowed-unsecured-connections) need_value "$1" $# && unsecured="$2" && shift ;;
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

interactive() {
    [ -z "$yes" ] && (: </dev/tty) 2>/dev/null
}

# ask VAR QUESTION DEFAULT FLAG: keeps a value already set, else asks, else takes the default.
ask() {
    eval "current=\${$1}"
    [ -z "$current" ] || return 0
    if interactive; then
        printf '%s [%s]: ' "$2" "$3" >/dev/tty
        read -r answer </dev/tty || answer=
        eval "$1=\${answer:-\$3}"
    elif [ -n "$3" ]; then
        eval "$1=\$3"
    else
        fail "no terminal to ask for $2: pass $4"
    fi
}

# Loopback needs no entry; the runner refuses the rest of what it cannot reach safely.
check_unsecured() {
    set -f
    old_ifs="$IFS"
    IFS=,
    for entry in $1; do
        case "$entry" in
        \[*\]:*) host="${entry%]:*}" && host="${host#[}" && port="${entry##*]:}" && family=6 ;;
        *:*) host="${entry%:*}" && port="${entry##*:}" && family=4 ;;
        *) host='' && port='' && family='' ;;
        esac
        valid=yes
        case "$port" in '' | *[!0-9]* | 0*) valid=no ;; *) [ "$port" -le 65535 ] || valid=no ;; esac
        case "$family" in
        4)
            IFS=.
            # shellcheck disable=SC2086  # the split into octets is the point
            set -- $host
            IFS=,
            [ $# -eq 4 ] || valid=no
            for octet; do
                case "$octet" in '' | *[!0-9]*) valid=no ;; *) [ "$octet" -le 255 ] || valid=no ;; esac
            done
            ;;
        6) case "$host" in '' | *[!0-9a-fA-F:.]* | *:*:*:*:*:*:*:*:*:*) valid=no ;; *:*) ;; *) valid=no ;; esac ;;
        *) valid=no ;;
        esac
        [ "$valid" = yes ] || {
            IFS="$old_ifs"
            set +f
            fail "$entry is not an address: --allowed-unsecured-connections takes IP:PORT or [IPv6]:PORT, comma separated, and refuses names such as localhost"
        }
    done
    IFS="$old_ifs"
    set +f
}

# Only a first install on a terminal asks; without one the list stays empty, as the flag left it.
ask_unsecured() {
    [ -z "$unsecured" ] && [ ! -f "$env_file" ] && interactive || return 0
    say "a Run reaches plain http MCP servers on loopback always; list the IP:PORT of any other, names such as localhost are refused"
    printf '%s [none]: ' "plain http MCP servers off this host, IP:PORT,..." >/dev/tty
    read -r answer </dev/tty || answer=
    case "$answer" in none | '') ;; *) unsecured="$answer" ;; esac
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

ask_secret() {
    interactive || fail "no terminal to ask for the enrollment token: pass --enrollment-token-file"
    printf 'enrollment token (not shown): ' >/dev/tty
    stty -echo </dev/tty
    read -r secret </dev/tty || secret=
    stty echo </dev/tty
    printf '\n' >/dev/tty
    [ -n "$secret" ] || fail "no enrollment token given"
}

paths() {
    case "$layout" in
    xdg)
        bin_dir="${XDG_DATA_HOME:-$HOME/.local/share}/naos/bin"
        conf_dir="${XDG_CONFIG_HOME:-$HOME/.config}/naos"
        state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/naos/agent"
        link="$bin_dir/runner"
        cli="$HOME/.local/bin/naos-runner"
        unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
        ;;
    system)
        # Outside /opt/naos, which the stack's system layout gives the runner's user to rename in.
        bin_dir=/usr/local/libexec/naos-runner
        conf_dir=/opt/naos/runner
        state_dir=/opt/naos/runner/state
        link=/usr/local/bin/naos-runner
        cli="$link"
        unit_dir=/etc/systemd/system
        ;;
    *) fail "--layout is xdg or system, not $layout" ;;
    esac
    env_file="$conf_dir/runner.env"
}

detect_layout() {
    [ -z "$layout" ] || return 0
    if [ -f /opt/naos/runner/runner.env ]; then layout=system; fi
    if [ -f "${XDG_CONFIG_HOME:-$HOME/.config}/naos/runner.env" ]; then layout=xdg; fi
}

choose_layout() {
    detect_layout
    [ -z "$layout" ] || return 0
    interactive || fail "no terminal to choose a layout: pass --layout xdg or --layout system"
    cat >/dev/tty <<EOF
Where should the runner live?
  xdg     ${XDG_DATA_HOME:-$HOME/.local/share}/naos/bin, ${XDG_CONFIG_HOME:-$HOME/.config}/naos,
          ${XDG_STATE_HOME:-$HOME/.local/state}/naos/agent, a systemd user unit; no sudo
  system  /usr/local/libexec/naos-runner, /opt/naos/runner/state, /usr/local/bin/naos-runner, a system unit
          that runs as $(id -un); needs sudo
EOF
    ask layout "layout" xdg --layout
}

as_root() {
    if [ "$(id -u)" = 0 ]; then "$@"; else sudo "$@"; fi
}

# Writes with root only where the system layout puts a file.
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

problems=

problem() {
    problems="$problems
  - $1
    fix: $2"
}

virtiofsd_version_ok() {
    version="$(/usr/libexec/virtiofsd --version 2>/dev/null |
        sed -n 's/[^0-9]*\([0-9][0-9]*\)\.\([0-9][0-9]*\).*/\1 \2/p' | head -n 1)"
    [ -n "$version" ] || return 1
    major="${version% *}"
    minor="${version#* }"
    [ "$major" -gt 1 ] || { [ "$major" -eq 1 ] && [ "$minor" -ge 13 ]; }
}

userns_ok() {
    [ "$(cat /proc/sys/user/max_user_namespaces 2>/dev/null || echo 0)" -gt 0 ] || return 1
    [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)" = 1 ] || return 0
    grep -ls 'userns' /etc/apparmor.d/* 2>/dev/null | xargs -r grep -l '/usr/libexec/virtiofsd' >/dev/null 2>&1
}

doctor() {
    problems=
    [ "$(uname -s)/$(uname -m)" = Linux/x86_64 ] ||
        problem "the runner is built for Linux on x86_64, this is $(uname -s)/$(uname -m)" "use an x86_64 Linux host"
    [ "$(id -u)" != 0 ] ||
        problem "running as root; the runner runs as an unprivileged user" "run the installer as that user, sudo is used where needed"
    { [ -r /dev/kvm ] && [ -w /dev/kvm ]; } ||
        problem "no read and write access to /dev/kvm" "enable KVM and add $(id -un) to the kvm group"
    { [ -r /dev/vhost-vsock ] && [ -w /dev/vhost-vsock ]; } ||
        problem "no read and write access to /dev/vhost-vsock" "$docs/vhost-vsock.md"
    for binary in /usr/bin/qemu-system-x86_64 /usr/bin/qemu-img /usr/bin/git; do
        [ -x "$binary" ] || problem "$binary is missing" "install the package that provides it"
    done
    virtiofsd_version_ok ||
        problem "/usr/libexec/virtiofsd is missing or older than 1.13" "$docs/build-virtiofsd.md"
    userns_ok ||
        problem "unprivileged user namespaces are off, or AppArmor allows none to virtiofsd" "$docs/build-virtiofsd.md"
    for ids in /etc/subuid /etc/subgid; do
        grep -q "^$(id -un):" "$ids" 2>/dev/null ||
            problem "$ids lists no range for $(id -un)" "sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 $(id -un)"
    done
    if [ -n "$api_url" ]; then
        curl -fsS --max-time 10 -o /dev/null "$api_url/healthz" ||
            problem "the api does not answer at $api_url/healthz" "check --api-url and that the stack is up"
    fi
    if [ "$systemd" = yes ]; then
        command -v systemctl >/dev/null || problem "no systemctl" "pass --no-systemd and start the runner yourself"
    fi
    if [ -n "$source_mode" ]; then
        command -v cargo >/dev/null || problem "no cargo to build the runner" "install Rust: https://rustup.rs"
    fi
    if [ "$layout" = system ] && [ "$(id -u)" != 0 ]; then
        command -v sudo >/dev/null || problem "the system layout needs sudo" "install sudo or use --layout xdg"
    fi
    if [ -n "$problems" ]; then
        echo "install-runner: doctor found problems:$problems" >&2
        return 1
    fi
    say "doctor: the host can run the runner"
}

# The checkout, and the label of what it holds: a tree with uncommitted changes is no commit.
local_source() {
    command -v git >/dev/null || fail "git is required with --from-source"
    source_dir="${source_dir:-$(dirname "$0")/..}"
    source_dir="$(cd "$source_dir" 2>/dev/null && git rev-parse --show-toplevel 2>/dev/null)" ||
        fail "--from-source needs a naos checkout"
    [ -f "$source_dir/packages/runner/Cargo.toml" ] || fail "$source_dir is not a naos checkout"
    stamped_runner="local-$(git -C "$source_dir" rev-parse --short HEAD)"
    [ -z "$(git -C "$source_dir" status --porcelain)" ] || stamped_runner="$stamped_runner-dirty"
    stamped_release="$stamped_runner"
}

# The release build, without the stubs the smoke test builds in.
build_local() {
    say "building the runner $stamped_runner from $source_dir"
    (cd "$source_dir" && cargo build --release --locked --quiet -p naos-runner) ||
        fail "could not build the runner in $source_dir"
    install_binary "$source_dir/target/release/naos-runner"
}

download() {
    asset="naos-runner-$stamped_runner-x86_64-linux-gnu"
    url="https://github.com/$repo/releases/download/runner-$stamped_runner"
    tmp="$(mktemp -d)"
    # The checksum travels in this script, not next to the asset, so replacing both takes two releases.
    [ -n "$stamped_runner_sha256" ] || fail "this install-runner.sh carries no runner checksum"
    curl -fsSL -o "$tmp/$asset" "$url/$asset" || fail "cannot download $asset"
    (cd "$tmp" && printf '%s  %s\n' "$stamped_runner_sha256" "$asset" | sha256sum -c - >/dev/null) ||
        fail "$asset does not match the checksum of release $stamped_release"
    install_binary "$tmp/$asset"
    rm -rf "$tmp"
}

install_binary() {
    put install -d -m 0755 "$bin_dir"
    put install -m 0755 "$1" "$bin_dir/runner-$stamped_runner"
    if [ "$layout" = system ]; then
        as_root ln -sfn "$bin_dir/runner-$stamped_runner" "$bin_dir/runner"
        as_root ln -sfn "$bin_dir/runner" "$link"
        [ ! -d /opt/naos/runner-bin ] || as_root rm -r /opt/naos/runner-bin
        # The command was /usr/local/bin/runner before it was named naos-runner.
        [ "$(readlink /usr/local/bin/runner 2>/dev/null)" != "$bin_dir/runner" ] ||
            as_root rm -f /usr/local/bin/runner
    else
        ln -sfn "$bin_dir/runner-$stamped_runner" "$link"
        install -d -m 0755 "${cli%/*}"
        ln -sfn "$link" "$cli"
    fi
}

configure() {
    owner="$(id -un)"
    group="$(id -gn)"
    put install -d -m 0700 -o "$owner" -g "$group" "$conf_dir" "$state_dir"
    token_path="$conf_dir/enrollment"
    if [ -n "$token_file" ]; then
        [ -r "$token_file" ] || fail "cannot read $token_file"
        (umask 077 && tr -d '\n' <"$token_file" >"$token_path.new")
        mv "$token_path.new" "$token_path"
    elif [ ! -s "$token_path" ] && [ ! -f "$state_dir/credentials.json" ]; then
        ask_secret
        (umask 077 && printf '%s' "$secret" >"$token_path.new")
        mv "$token_path.new" "$token_path"
    fi
    {
        echo "NAOS_AGENT_API_URL=$api_url"
        echo "NAOS_AGENT_NAME=$name"
        echo "NAOS_AGENT_STATE_DIR=$state_dir"
        echo "NAOS_AGENT_ENROLLMENT_TOKEN_FILE=$token_path"
        [ -z "$capacity" ] || echo "NAOS_AGENT_CAPACITY=$capacity"
        [ -z "$zone" ] || echo "NAOS_AGENT_ZONE=$zone"
        [ -z "$labels" ] || echo "NAOS_AGENT_LABELS=$labels"
        [ -z "$web_url" ] || echo "NAOS_AGENT_WEB_URL=$web_url"
        [ -z "$unsecured" ] || echo "NAOS_AGENT_ALLOWED_UNSECURED_CONNECTIONS=$unsecured"
    } >"$env_file.new"
    chmod 0600 "$env_file.new"
    mv "$env_file.new" "$env_file"
}

linger_on() {
    loginctl show-user "$(id -un)" -p Linger 2>/dev/null | grep -qx Linger=yes
}

install_unit() {
    [ "$systemd" = yes ] || return 0
    if [ "$layout" = system ]; then
        user_line="User=$(id -un)"
        target=multi-user.target
    else
        user_line=
        target=default.target
    fi
    unit="$(mktemp)"
    cat >"$unit" <<EOF
[Unit]
Description=naos runner
After=network-online.target
Wants=network-online.target

[Service]
$user_line
Environment=NAOS_AGENT_ENV_FILE=$env_file
ExecStart=$link
# The VMs and their helpers outlive a restart of the runner, which takes them back.
KillMode=process
Restart=on-failure
RestartSec=5

[Install]
WantedBy=$target
EOF
    put install -d -m 0755 "$unit_dir"
    put install -m 0644 "$unit" "$unit_dir/$unit_name"
    rm -f "$unit"
    systemctl_unit daemon-reload
    systemctl_unit enable "$unit_name" >/dev/null 2>&1
    systemctl_unit restart "$unit_name"
    say "the runner runs as $unit_name"
    [ "$layout" = xdg ] || return 0
    linger_on && return 0
    ask_yes linger "keep the runner running after you log out (loginctl enable-linger)?"
    [ "$linger" = yes ] || return 0
    if loginctl enable-linger "$(id -un)" 2>/dev/null || as_root loginctl enable-linger "$(id -un)"; then
        # Linger is per user, so uninstall mentions it only when this script turned it on.
        : >"$conf_dir/linger-enabled"
    else
        say "could not enable linger, run: sudo loginctl enable-linger $(id -un)"
    fi
}

confirm() {
    [ -z "$force" ] || return 0
    interactive || fail "no terminal to confirm: pass --force"
    printf '%s\nremove all of it? [y/N]: ' "$1" >/dev/tty
    read -r answer </dev/tty || answer=
    case "$answer" in [yY]*) ;; *) fail "nothing removed" ;; esac
}

# The runner keeps its VMs in its user's home in both layouts, unless runner.env names a directory.
runs_path() {
    runs_dir="$(setting NAOS_AGENT_VM_DIR)"
    if [ -z "$runs_dir" ] && [ "$layout" = system ]; then
        owner="$(sed -n 's/^User=//p' "$unit_dir/$unit_name" 2>/dev/null || true)"
        home="$(getent passwd "${owner:-$(id -un)}" | cut -d: -f6)"
        runs_dir="${home:-$HOME}/.local/state/naos/runs"
    elif [ -z "$runs_dir" ]; then
        runs_dir="${XDG_STATE_HOME:-$HOME/.local/state}/naos/runs"
    fi
    case "$runs_dir" in
    /*) ;;
    *) fail "NAOS_AGENT_VM_DIR in $env_file is not an absolute path: $runs_dir" ;;
    esac
}

# Counts the VMs whose changes were neither merged nor found empty.
unmerged() {
    count=0
    for vm in "$runs_dir"/vm_* "$runs_dir"/archive/vm_*; do
        if [ ! -f "$vm/upper.img" ] || [ -f "$vm/merge/result.json" ]; then continue; fi
        [ "$(cat "$vm/diff.json" 2>/dev/null)" = '{"entries":[]}' ] || count=$((count + 1))
    done
    echo "$count"
}

# Only what the runner creates goes: a directory set by hand can hold other files.
remove_runs() {
    [ -d "$runs_dir" ] || return 0
    rm -rf "$runs_dir"/vm_* "$runs_dir/archive" "$runs_dir/images" 2>/dev/null ||
        as_root rm -rf "$runs_dir"/vm_* "$runs_dir/archive" "$runs_dir/images"
    rmdir "$runs_dir" 2>/dev/null || say "$runs_dir is not empty or cannot be removed, so it stays"
    case "$runs_dir" in */naos/runs) rmdir "${runs_dir%/*}" 2>/dev/null || true ;; esac
}

# The state can hold files of the Runs' user namespaces, which only root removes.
# Stopping the unit leaves the VMs running; the brackets keep the pattern from matching itself.
refuse_running_vms() {
    vms="([q]emu|[v]irtiofsd|[m]ount-secrets).*$runs_dir/vm_"
    ! pgrep -f "$vms" >/dev/null 2>&1 ||
        fail "VMs still run from $runs_dir; stop their Runs, then run uninstall again. If the runner no longer works, stop the VMs with: pkill -f '$vms'"
}

uninstall() {
    detect_layout
    [ -n "$layout" ] || { say "no runner is installed" && return 0; }
    paths
    runs_path
    # While the runner still works, so it can stop the Runs and collect their changes.
    refuse_running_vms
    pending="$(unmerged)"
    [ "$pending" = 0 ] ||
        echo "WARNING: $pending VM(s) in $runs_dir may hold changes that were not merged; they are removed too" >&2
    confirm "This removes the naos runner: $unit_name, $cli, the binaries in $bin_dir,
the settings and the enrollment token in $conf_dir, the state in $state_dir and
the Run data in $runs_dir: VM disks and logs, images, and archive/ with
the agent's changes and the merge backups of host files."
    if [ -f "$unit_dir/$unit_name" ]; then
        systemctl_unit disable --now "$unit_name" >/dev/null 2>&1 || true
    fi
    # A Run may have started before the runner stopped.
    refuse_running_vms
    if [ -f "$unit_dir/$unit_name" ]; then
        put rm -f "$unit_dir/$unit_name"
        systemctl_unit daemon-reload
    fi
    put rm -f "$link"
    [ "$(readlink "$cli" 2>/dev/null)" != "$link" ] || rm -f "$cli"
    enabled_linger=
    [ ! -f "$conf_dir/linger-enabled" ] || enabled_linger=yes
    put rm -rf "$bin_dir" "$env_file" "$conf_dir/enrollment" "$conf_dir/linger-enabled"
    put rm -rf "$state_dir" 2>/dev/null || as_root rm -rf "$state_dir"
    remove_runs
    if [ "$layout" = system ]; then
        as_root rm -rf "$conf_dir" /opt/naos/runner-bin
        as_root rmdir "${conf_dir%/*}" 2>/dev/null || true
    else
        rmdir "$conf_dir" "${bin_dir%/*}" "${state_dir%/*}" 2>/dev/null || true
    fi
    say "removed the runner"
    [ -z "$enabled_linger" ] || ! linger_on ||
        say "the installer turned linger on and it stays on; turn it off with: loginctl disable-linger"
}

if [ "$command" = doctor ]; then
    detect_layout
    if [ -n "$layout" ]; then
        paths
        api_url="${api_url:-$(setting NAOS_AGENT_API_URL)}"
    fi
    doctor
    exit
fi

if [ "$command" = uninstall ]; then
    uninstall
    exit 0
fi

[ -z "$source_mode" ] || local_source
choose_layout
paths

api_url="${api_url:-$(setting NAOS_AGENT_API_URL)}"
name="${name:-$(setting NAOS_AGENT_NAME)}"
capacity="${capacity:-$(setting NAOS_AGENT_CAPACITY)}"
zone="${zone:-$(setting NAOS_AGENT_ZONE)}"
labels="${labels:-$(setting NAOS_AGENT_LABELS)}"
web_url="${web_url:-$(setting NAOS_AGENT_WEB_URL)}"
unsecured="${unsecured:-$(setting NAOS_AGENT_ALLOWED_UNSECURED_CONNECTIONS)}"
ask api_url "naos api url" "" --api-url
ask name "runner name" "$(uname -n)" --name
if [ ! -f "$env_file" ]; then
    ask capacity "Runs at once" 1 --capacity
fi
ask_unsecured
unsecured="$(printf '%s' "$unsecured" | tr -d ' ')"
[ -z "$unsecured" ] || check_unsecured "$unsecured"
if command -v systemctl >/dev/null; then
    ask_yes systemd "install the systemd unit?"
else
    systemd="${systemd:-no}"
fi

doctor || exit 1

if [ -n "$source_mode" ]; then
    build_local
    from="$source_dir"
else
    download
    from="naos $stamped_release"
fi
configure
install_unit
say "runner $stamped_runner of $from installed, $cli"
case ":$PATH:" in *":${cli%/*}:"*) ;; *) say "${cli%/*} is not on PATH; add it to call naos-runner" ;; esac
[ "$systemd" = yes ] || say "start it with: NAOS_AGENT_ENV_FILE=$env_file $link"
