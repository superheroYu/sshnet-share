#!/bin/sh
# Private Linux side of _sandbox.py. No host sshd, user accounts or SSH files.
set -eu
umask 077
ulimit -c 0
ulimit -n 128
PATH=/usr/bin:/bin
export PATH
[ "$#" = 3 ] || exit 2
uid=$(id -u)
gid=$(id -g)
[ "$uid" != 0 ] || { echo "Run as an ordinary user" >&2; exit 2; }
[ -x /usr/bin/bwrap ] && [ -x /usr/sbin/sshd ] || {
    echo "Sandbox requires Bubblewrap and OpenSSH in the test distribution" >&2
    exit 2
}
work=$(mktemp -d /tmp/sshnet_r3_XXXXXXXXXX)
cleanup() {
    rm -f -- "$work/passwd" "$work/group" "$work/nsswitch.conf"
    rmdir -- "$work"
}
trap cleanup EXIT
printf 'probe:x:%s:%s::/tmp/probe:/bin/dash\n' "$uid" "$gid" > "$work/passwd"
printf 'probe:x:%s:\n' "$gid" > "$work/group"
printf 'passwd: files\ngroup: files\nhosts: files\n' > "$work/nsswitch.conf"

# The only channel between the two loopback namespaces is the fixture's
# stdin/stdout. Do not fall back to the distribution's network or sshd.
exec_path=$PWD/tests/regression/_sandbox.py
helper=$PWD/src-tauri/src/lease_helper.py
/usr/bin/bwrap --unshare-user --uid "$uid" --gid "$gid" --unshare-pid --unshare-net \
    --unshare-ipc --new-session --die-with-parent --clearenv \
    --setenv HOME /tmp/probe --setenv PATH /usr/bin:/bin \
    --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/sbin /sbin \
    --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
    --ro-bind "$work" /etc --proc /proc --dev /dev --tmpfs /tmp --dir /run/sshd \
    --ro-bind "$exec_path" /bridge.py --ro-bind "$helper" /helper.py --chdir /tmp \
    /usr/bin/python3 -I -B -u /bridge.py child "$1" "$2" "$3"
