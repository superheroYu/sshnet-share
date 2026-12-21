"""Run the exact product command through local POSIX shells as an ordinary user."""

import argparse
import base64
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile

HEADER = struct.Struct("!cII")
HOST = "127.0.0.1"
HELPER = Path(__file__).resolve().parents[2] / "src-tauri" / "src" / "lease_helper.py"


def expect(proc, kind, sid, length):
    header = proc.stdout.read(HEADER.size)
    if header != HEADER.pack(kind, sid, length):
        raise RuntimeError(f"Expected {kind!r}/{sid}/{length}, got {header!r}")
    payload = proc.stdout.read(length)
    if len(payload) != length:
        raise RuntimeError("Incomplete shell transport payload")
    return payload


def check(shell, blob, folder):
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        port = probe.getsockname()[1]
    # Same format string as lease_command() in src-tauri/src/lease.rs.
    command = f"""python3 -I -B -u -c 'import base64;exec(base64.b64decode("{blob}"))' {port}"""
    env = {"PATH": os.defpath, "HOME": folder, "TMPDIR": folder}
    with subprocess.Popen(
        [shell, "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, cwd=folder, env=env, start_new_session=True,
    ) as proc:
        signal.alarm(12)
        try:
            expect(proc, b"R", port, 0)
            challenge = expect(proc, b"P", 0, 16)
            proc.stdin.write(HEADER.pack(b"A", 0, 16) + challenge)
            proc.stdin.flush()
            with socket.create_connection((HOST, port), timeout=3) as client:
                expect(proc, b"O", 1, 0)
                client.sendall(b"!")
                if expect(proc, b"D", 1, 1) != b"!":
                    raise RuntimeError("Shell changed the TCP payload")
                proc.stdin.write(HEADER.pack(b"G", 0, 0) + HEADER.pack(b"W", 1, 0))
                proc.stdin.close()
                code = proc.wait(5)
            stderr = proc.stderr.read()
            if code or stderr:
                raise RuntimeError(f"Unexpected exit {code} after stdin EOF: {stderr[:160]!r}")
        finally:
            signal.alarm(0)
            if proc.poll() is None:
                # Only the private process group created above, never an ambient shell.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(5)
    with socket.socket() as again:
        again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        again.bind((HOST, port))
    print(f"PASS {shell}: {len(command)} chars, R/P challenge, TCP traffic, EOF and port reuse")


def timeout(*_):
    raise TimeoutError("No response from the isolated shell fixture")


if __name__ == "__main__":
    if os.name != "posix" or os.geteuid() == 0:
        sys.exit("Run in a POSIX environment as an ordinary user")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("helper", nargs="?", type=Path, default=HELPER)
    parser.add_argument("shells", nargs="*", default=["/bin/dash", "/bin/bash"])
    args = parser.parse_args()
    blob = base64.b64encode(args.helper.read_bytes()).decode("ascii")
    signal.signal(signal.SIGALRM, timeout)
    with tempfile.TemporaryDirectory(prefix="sshnet_fable_shell_") as temp:
        for shell in args.shells:
            check(shell, blob, temp)
