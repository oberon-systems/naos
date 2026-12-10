#!/bin/sh
# Installs naos-cli, the terminal client, of a naos release or of a naos checkout:
#   curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-cli.sh | sh -s -- --help
#   release/install-cli.sh --from-source
set -eu

stamped_release=
stamped_cli=
stamped_cli_sha256_x86_64=
stamped_cli_sha256_aarch64=

repo="${NAOS_REPO:-oberon-systems/naos}"

usage() {
    cat <<EOF
usage: install-cli.sh [install|update|uninstall] [flags]

Without a command, or with install or update, it installs or upgrades naos-cli; uninstall
logs it out and removes it.

  --release X.Y.Z        naos release to install (default: the latest)
  --from-source [DIR]    build and install the naos-cli of the checkout in DIR instead of a release
                         (default: the checkout holding this script; needs cargo)
  --layout system|xdg    system: /usr/local/bin, through sudo when needed (default);
                         xdg: ~/.local/bin, no sudo
  --yes                  never ask
  --force                uninstall without asking
EOF
}

fail() {
    echo "install-cli: $*" >&2
    exit 1
}

say() {
    echo "install-cli: $*"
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
    curl -fsSL -o "$dir/install-cli.sh" "$base/install-cli.sh" ||
        fail "release $1 has no install-cli.sh"
    curl -fsSL -o "$dir/SHA256SUMS" "$base/SHA256SUMS" || fail "release $1 has no SHA256SUMS"
    (cd "$dir" && grep ' install-cli.sh$' SHA256SUMS | sha256sum -c - >/dev/null) ||
        fail "install-cli.sh of $1 does not match its SHA256SUMS"
    shift
    status=0
    NAOS_INSTALL_DELEGATED=1 sh "$dir/install-cli.sh" "$@" || status=$?
    rm -rf "$dir"
    exit "$status"
}

wanted=
source_mode=
removing=
previous=
for arg in "$@"; do
    case "$arg" in -h | --help) usage && exit 0 ;; esac
    [ "$previous" != --release ] || wanted="$arg"
    [ "$arg" != --from-source ] || source_mode=yes
    [ "$arg" != uninstall ] || removing=yes
    previous="$arg"
done
for tool in curl sha256sum; do
    command -v "$tool" >/dev/null || fail "$tool is required"
done
[ -z "$source_mode" ] || [ -z "$wanted" ] || fail "--release and --from-source exclude each other"
# Only an install fetches a release; uninstall works on what is there.
if [ -z "$source_mode" ] && [ -z "$removing" ]; then
    target="${wanted:-$(latest_release)}"
    [ "$target" = "$stamped_release" ] || delegate "$target" "$@"
fi

command=install
source_dir=''
layout=system
yes=''
force=''
while [ $# -gt 0 ]; do
    case "$1" in
    install | update) command=install ;;
    uninstall) command=uninstall ;;
    --release) need_value "$1" $# && shift ;;
    --from-source)
        case "${2:-}" in
        '' | -* | install | update | uninstall) ;;
        *) source_dir="$2" && shift ;;
        esac
        ;;
    --layout) need_value "$1" $# && layout="$2" && shift ;;
    --yes) yes=1 ;;
    --force) force=1 ;;
    *) fail "unknown argument $1, see --help" ;;
    esac
    shift
done

case "$layout" in
system) bin_dir=/usr/local/bin ;;
xdg) bin_dir="${HOME:?HOME is not set}/.local/bin" ;;
*) fail "--layout is system or xdg" ;;
esac
binary="$bin_dir/naos-cli"

as_root() {
    if [ "$(id -u)" = 0 ]; then
        "$@"
    else
        command -v sudo >/dev/null || fail "$bin_dir needs root and there is no sudo; try --layout xdg"
        sudo "$@"
    fi
}

put() {
    if [ -w "$bin_dir" ] || { [ ! -e "$bin_dir" ] && [ "$layout" = xdg ]; }; then
        "$@"
    else
        as_root "$@"
    fi
}

arch() {
    case "$(uname -m)" in
    x86_64 | amd64) echo x86_64 ;;
    aarch64 | arm64) echo aarch64 ;;
    *) fail "naos-cli is built for x86_64 and aarch64, not $(uname -m)" ;;
    esac
}

# Written next to the old one and moved over it, so a running naos-cli keeps its file.
install_binary() {
    put install -d -m 0755 "$bin_dir"
    put install -m 0755 "$1" "$binary.new"
    put mv -f "$binary.new" "$binary"
}

download() {
    machine="$(arch)"
    case "$machine" in
    x86_64) sha256="$stamped_cli_sha256_x86_64" ;;
    *) sha256="$stamped_cli_sha256_aarch64" ;;
    esac
    # The checksum travels in this script, not next to the asset, so replacing both takes two releases.
    if [ -z "$stamped_cli" ] || [ -z "$sha256" ]; then
        fail "this install-cli.sh carries no naos-cli checksum"
    fi
    asset="naos-cli-$stamped_cli-$machine-linux-musl"
    tmp="$(mktemp -d)"
    curl -fsSL -o "$tmp/$asset" "https://github.com/$repo/releases/download/cli-$stamped_cli/$asset" ||
        fail "cannot download $asset"
    (cd "$tmp" && printf '%s  %s\n' "$sha256" "$asset" | sha256sum -c - >/dev/null) ||
        fail "$asset does not match the checksum of release $stamped_release"
    install_binary "$tmp/$asset"
    rm -rf "$tmp"
    say "naos-cli $stamped_cli of naos $stamped_release installed as $binary"
}

build_local() {
    command -v git >/dev/null || fail "git is required with --from-source"
    command -v cargo >/dev/null || fail "cargo is required with --from-source"
    source_dir="${source_dir:-$(dirname "$0")/..}"
    source_dir="$(cd "$source_dir" 2>/dev/null && git rev-parse --show-toplevel 2>/dev/null)" ||
        fail "--from-source needs a naos checkout"
    [ -f "$source_dir/packages/cli/Cargo.toml" ] || fail "$source_dir is not a naos checkout"
    label="local-$(git -C "$source_dir" rev-parse --short HEAD)"
    [ -z "$(git -C "$source_dir" status --porcelain)" ] || label="$label-dirty"
    say "building naos-cli $label from $source_dir"
    (cd "$source_dir" && cargo build --release --locked --quiet -p naos-cli) ||
        fail "could not build naos-cli in $source_dir"
    install_binary "$source_dir/target/release/naos-cli"
    say "naos-cli $label installed as $binary"
}

confirm() {
    [ -z "$force" ] || return 0
    if [ -n "$yes" ] || ! (: </dev/tty) 2>/dev/null; then
        fail "$1: pass --force to do it without asking"
    fi
    printf 'install-cli: %s? [y/N] ' "$1" >/dev/tty
    read -r answer </dev/tty
    case "$answer" in y | Y | yes) ;; *) fail "nothing removed" ;; esac
}

# The saved credential is ended on the api first, so it outlives no install.
uninstall() {
    [ -e "$binary" ] || fail "no naos-cli at $binary"
    confirm "remove $binary and log it out"
    "$binary" logout >/dev/null 2>&1 || true
    put rm -f "$binary"
    say "naos-cli removed from $binary"
}

if [ "$command" = uninstall ]; then
    uninstall
elif [ -n "$source_mode" ]; then
    build_local
else
    download
fi
case ":$PATH:" in *":$bin_dir:"*) ;; *) say "$bin_dir is not on PATH; add it to call naos-cli" ;; esac
