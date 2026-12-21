"""Real OpenSSH wire test. Run in Ubuntu with python3 -I -B tests/ssh_real_sshd.py."""

import base64
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import pwd
import socket
import struct
import subprocess
import sys
import tempfile


HOST = "127.0.0.1"
USER = "sshnet-test"
HOME = "/home/" + USER
HEADER = struct.Struct("!cII")


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def sandbox():
    """Use a private process and loopback network namespace, with no host home or /etc."""
    path = Path(__file__).resolve()
    source = path.parents[1] / "src-tauri/src/lease_helper.py"
    with tempfile.TemporaryDirectory(prefix="sshnet-etc-", dir="/tmp") as tmp:
        etc = Path(tmp)
        # One synthetic account for our own UID. No PAM, login shell, or dotfiles.
        (etc / "passwd").write_text(f"{USER}:x:{os.getuid()}:{os.getgid()}::{HOME}:/bin/dash\n")
        (etc / "group").write_text(f"{USER}:x:{os.getgid()}:\n")
        (etc / "hosts").write_text(f"{HOST} localhost\n")
        (etc / "nsswitch.conf").write_text("passwd: files\ngroup: files\nhosts: files\n")
        subprocess.run([
            "/usr/bin/bwrap", "--die-with-parent", "--unshare-pid", "--unshare-net",
            "--clearenv", "--setenv", "HOME", HOME, "--setenv", "PATH", "/usr/bin",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
            "--symlink", "usr/sbin", "/sbin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(etc), "/etc",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--dir", "/run/sshd", "--dir", HOME, "--chdir", HOME,
            "--ro-bind", str(path), "/case/driver.py", "--ro-bind", str(source), "/case/helper.py",
            "/usr/bin/python3", "-I", "-B", "/case/driver.py", "--inside",
        ], check=True, timeout=45)


@contextmanager
def child(command, **kwargs):
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(command, stderr=errors, **kwargs)
        try:
            yield proc, errors
        except Exception:
            errors.seek(0)
            print(errors.read().decode(errors="replace")[-1000:], file=sys.stderr)
            raise
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def conversation(client, port):
    def send(kind, sid=0, payload=b""):
        client.stdin.write(HEADER.pack(kind, sid, len(payload)) + payload)
        client.stdin.flush()

    def receive():
        header = client.stdout.read(HEADER.size)
        check(len(header) == HEADER.size, "SSH closed before a complete frame")
        kind, sid, size = HEADER.unpack(header)
        check(size <= 16384, "Unexpected helper output")
        data = client.stdout.read(size)
        check(len(data) == size, "Truncated helper frame")
        return kind, sid, data

    check(receive() == (b"R", port, b""), "Listener did not start on its assigned port")
    kind, sid, challenge = receive()
    check((kind, sid, len(challenge)) == (b"P", 0, 16), "Missing lease challenge")
    send(b"A", 0, challenge)
    kind, sid, renewal = receive()
    check((kind, sid, len(renewal)) == (b"P", 0, 16) and challenge != renewal, "Lease did not renew")
    send(b"A", 0, renewal)
    print(f"Helper ready on {HOST}:{port}, fresh lease challenge verified")
    with socket.create_connection((HOST, port), timeout=5) as peer, peer.makefile("rb") as response:
        kind, stream, data = receive()
        check(kind == b"O" and stream and not data, "Expected stream open")
        grants = writes = frames = 0

        def step():
            nonlocal grants, writes, frames
            kind, sid, data = receive()
            if kind == b"P" and sid == 0 and len(data) == 16:
                send(b"A", 0, data)
            elif kind == b"G" and sid == 0 and not data:
                grants += 1
            elif kind == b"W" and sid == stream and not data:
                writes += 1
            elif kind == b"D" and sid == stream and data:
                send(b"G")  # Global pipe credit is independent of stream credit.
                send(b"W", stream)
                send(b"D", stream, data)
                frames += 1
                return len(data)
            else:
                raise RuntimeError(f"Unexpected frame {kind!r} for stream {sid}")
            return 0

        # Send more than a complete credit window in each direction.
        for _ in range(48):
            block = os.urandom(12001)
            peer.sendall(block)
            echoed = 0
            while echoed < len(block) or grants < frames or writes < frames:
                echoed += step()
            check(response.read(len(block)) == block, "Binary echo mismatch")
        peer.shutdown(socket.SHUT_WR)
        check(receive() == (b"F", stream, b""), "Missing request FIN")
        tail = b"after request EOF"
        send(b"D", stream, tail)
        send(b"F", stream)
        while grants < frames + 1 or writes < frames + 1:
            step()
        check(grants == writes == frames + 1, "Inconsistent stream and global credits")
        check(response.read(len(tail)) == tail, "Lost reply after request FIN")
        check(not response.read(1), "Missing response EOF")
        print(f"Binary echo OK, {48 * 12001} bytes each way, {grants} G and {writes} W, FIN/EOF OK")


def real_sshd():
    check(Path.cwd() == Path(HOME) and pwd.getpwuid(os.getuid()).pw_name == USER
          and [name for _, name in socket.if_nameindex()] == ["lo"], "Missing isolation")
    os.umask(0o077)
    for key in ("host", "client"):
        subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
    Path("known_hosts").write_bytes(b"test-host " + Path("host.pub").read_bytes())
    Path("allowed").write_bytes(b"restrict " + Path("client.pub").read_bytes())
    Path("sshd_config").write_text(f"""HostKey {HOME}/host
AuthorizedKeysFile {HOME}/allowed
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
UsePAM no
PermitUserRC no
PermitTTY no
DisableForwarding yes
AllowUsers {USER}
ListenAddress 127.0.0.1
""")
    script = base64.b64encode(Path("/case/helper.py").read_bytes()).decode("ascii")
    with ExitStack() as stack:
        listener = stack.enter_context(socket.socket())
        listener.bind((HOST, 0))
        listener.listen(1)
        listener.settimeout(5)
        with socket.socket() as spare:
            spare.bind((HOST, 0))
            port = spare.getsockname()[1]
        command = f"""python3 -I -B -u -c 'import base64;exec(base64.b64decode("{script}"))' {port}"""
        client, _ = stack.enter_context(child([
            "/usr/bin/ssh", "-T", "-F", "/dev/null", "-i", "client", "-o", "IdentityAgent=none",
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "HostKeyAlias=test-host",
            "-o", "GlobalKnownHostsFile=none", "-o", "UserKnownHostsFile=known_hosts",
            "-o", "StrictHostKeyChecking=yes", "-o", "ClearAllForwardings=yes",
            "-o", "ForwardAgent=no", "-o", "ConnectTimeout=5", "-p", str(listener.getsockname()[1]),
            "-l", USER, HOST, command,
        ], stdin=subprocess.PIPE, stdout=subprocess.PIPE))
        # A single accepted socket, with no persistent daemon or system service.
        with listener.accept()[0] as conn:
            listener.close()
            daemon, server_log = stack.enter_context(child(
                ["/usr/sbin/sshd", "-i", "-e", "-f", f"{HOME}/sshd_config"], stdin=conn, stdout=conn,
            ))
        conversation(client, port)
        client.stdin.close()
        check(client.wait(timeout=5) == 0, "SSH client failed")
        status = daemon.wait(timeout=5)
        # Ubuntu sshd -i can exit 255 on SSH_DISCONNECT_BY_APPLICATION (11).
        # Accept that only after client success and a matching disconnect record.
        server_log.seek(0)
        clean_disconnect = b":11: disconnected by user" in server_log.read()
        check(status == 0 or (status == 255 and clean_disconnect), f"sshd exited with {status}")
        with socket.socket() as rebound:
            rebound.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            rebound.bind((HOST, port))
            rebound.listen()
            print(f"OpenSSH single-session shutdown and rebind OK on {HOST}:{port}, uid {os.getuid()}")


if __name__ == "__main__":
    check(sys.platform == "linux" and os.getuid() == os.geteuid() != 0, "Requires unprivileged Linux")
    if sys.argv[1:] == ["--inside"]:
        real_sshd()
    else:
        sandbox()
