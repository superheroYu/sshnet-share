"""Run the exact product command through local POSIX shells as an ordinary user."""

import argparse
import base64
from contextlib import contextmanager
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
from threading import Timer

HEADER = struct.Struct("!cII")
HOST = "127.0.0.1"
HELPER = Path(__file__).resolve().parents[2] / "src-tauri" / "src" / "lease_helper.py"


def expect(proc, kind, sid, length):
    header = proc.stdout.read(HEADER.size)
    if not header:
        raise RuntimeError(f"Unexpected shell EOF: {proc.stderr.read(240)!r}")
    if header != HEADER.pack(kind, sid, length):
        raise RuntimeError(f"Expected {kind!r}/{sid}/{length}, got {header!r}")
    payload = proc.stdout.read(length)
    if len(payload) != length:
        raise RuntimeError("Incomplete shell transport payload")
    return payload


@contextmanager
def launch(shell, command, folder):
    if os.name == "nt":
        # Git Bash only. Do not invoke Windows bash.exe, which can start WSL.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import ssh_loopback as loop
        root = Path(folder)
        startup = root / "fixture.bash"
        startup.write_bytes(b'python3() {\n    exec "$SSHNET_PYTHON" "$@"\n}\n')
        # The Windows MSYS argument adapter can truncate a long -c value.
        # Parse the same bytes as an isolated script with SSH stdin intact.
        script = root / "command.bash"
        script.write_bytes(command.encode("ascii") + b"\n")
        args = [shell, "--noprofile", "--norc", script.name]
        with loop.isolated_child(args, root, pipes=True, BASH_ENV=startup.as_posix(),
                                 SSHNET_PYTHON=Path(sys.executable).as_posix(),
                                 MSYS2_ARG_CONV_EXCL="*") as proc:
            timer = Timer(15, proc.kill)
            timer.start()
            try:
                yield proc
            finally:
                timer.cancel()
        return

    env = {"PATH": os.defpath, "HOME": folder, "TMPDIR": folder}
    with subprocess.Popen(
        [shell, "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, cwd=folder, env=env, start_new_session=True,
    ) as proc:
        signal.alarm(12)
        try:
            yield proc
        finally:
            signal.alarm(0)
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(5)


def check(shell, blob, folder, flag):
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        port = probe.getsockname()[1]
    # Same format string as lease_command() in src-tauri/src/lease.rs.
    command = f"""python3 -I -B -u -c 'import base64;exec(base64.b64decode("{blob}"))' {port}"""
    if flag:
        command += " " + flag
    with launch(shell, command, folder) as proc:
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
    with socket.socket() as again:
        again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        again.bind((HOST, port))
    print(f"PASS {shell}: {len(command)} chars, R/P challenge, TCP traffic, EOF and port reuse")


def timeout(*_):
    raise TimeoutError("No response from the isolated shell fixture")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("helper", nargs="?", type=Path, default=HELPER)
    parser.add_argument("shells", nargs="*", default=["/bin/dash", "/bin/bash"])
    parser.add_argument("--git-bash", action="store_true", help="Use a private Git for Windows Bash process")
    args = parser.parse_args()
    if os.name == "nt" and args.git_bash:
        bash = Path(os.environ["ProgramFiles"]) / "Git" / "usr" / "bin" / "bash.exe"
        if not bash.is_file() or args.helper != HELPER or args.shells != ["/bin/dash", "/bin/bash"]:
            parser.error("Git Bash requires the default helper and Git for Windows in Program Files")
        args.shells = [str(bash)]
    elif os.name != "posix" or os.geteuid() == 0 or args.git_bash:
        parser.error("Run as an ordinary POSIX user or pass --git-bash on Windows")
    blob = base64.b64encode(args.helper.read_bytes()).decode("ascii")
    if os.name == "posix":
        signal.signal(signal.SIGALRM, timeout)
    with tempfile.TemporaryDirectory(prefix="sshnet_regression_shell_") as temp:
        for shell in args.shells:
            for flag in ("", "--throughput", "--weak-network"):
                check(shell, blob, temp, flag)
