#!/bin/bash
# Reads one {"cols":N,"rows":M} per line from the control port and resizes
# hvc0, which is the tty tmux sizes its session to. The port gives EOF while
# the runner holds no connection, so the read is reopened rather than trusted.
# "redraw":true has tmux paint the screen again for a viewer that just came in.
# {"clock":N} sets the time: kvmclock stands still while the runner holds the VM paused.

upper=/run/naos/upper
# A frozen disk stalls every writer, so it thaws on its own past this.
held=120

port=""
while [ -z "$port" ]; do
    for name in /sys/class/virtio-ports/*/name; do
        [ "$(cat "$name" 2>/dev/null)" = naos.ctl ] || continue
        port=${name%/name}
        port=/dev/${port##*/}
        break
    done
    [ -n "$port" ] || sleep 5
done

id_of() {
    sed -n "s/.*\"$1\" *: *\"\\([A-Za-z0-9_-]\\{1,64\\}\\)\".*/\\1/p" <<<"$2"
}

answer() {
    printf '{"%s":"%s"}\n' "$1" "$2" >&3
}

resize() {
    cols=$(printf '%s' "$1" | sed -n 's/.*"cols" *: *\([0-9]\{1,\}\).*/\1/p')
    rows=$(printf '%s' "$1" | sed -n 's/.*"rows" *: *\([0-9]\{1,\}\).*/\1/p')
    if [ -z "$cols" ] || [ -z "$rows" ]; then
        return 0
    fi
    stty -F /dev/hvc0 rows "$rows" cols "$cols" 2>/dev/null || true
    case "$1" in
    *'"redraw":true'*) su naos -s /bin/sh -c 'tmux refresh-client -t /dev/hvc0' 2>/dev/null || true ;;
    esac
}

clock() {
    local seconds
    seconds=$(sed -n 's/.*"clock" *: *\([0-9]\{1,12\}\).*/\1/p' <<<"$1")
    [ -z "$seconds" ] || date -s "@$seconds" >/dev/null 2>&1 || true
}

# Holds the upper disk still while the runner starts a checkpoint's copy, until it says thaw,
# lets go of the port or goes quiet; sizes that come meanwhile still apply.
freeze() {
    local id=$1 line until=$((SECONDS + held))
    if ! mountpoint -q "$upper"; then
        answer failed "$id"
        return
    fi
    sync -f "$upper" 2>/dev/null || sync
    if ! fsfreeze -f "$upper"; then
        answer failed "$id"
        return
    fi
    answer frozen "$id"
    while [ "$SECONDS" -lt "$until" ] && IFS= read -r -t $((until - SECONDS)) line <&3; do
        [ "$(id_of thaw "$line")" = "$id" ] && break
        resize "$line"
    done
    fsfreeze -u "$upper"
    answer thawed "$id"
}

while true; do
    exec 3<>"$port" || {
        sleep 1
        continue
    }
    while IFS= read -r line <&3; do
        id=$(id_of freeze "$line")
        if [ -n "$id" ]; then
            freeze "$id"
        elif [[ $line == *'"clock"'* ]]; then
            clock "$line"
        else
            resize "$line"
        fi
    done
    exec 3<&-
    sleep 1
done
