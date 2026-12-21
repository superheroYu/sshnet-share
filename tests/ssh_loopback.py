"""Run the ignored Windows OpenSSH retry test. See docs/ssh-loopback.md."""

import argparse
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import uuid

import asyncssh
import ntsecuritycon
import psutil
import win32api
import win32con
import win32job
import win32security


HOST = "127.0.0.1"
USER = "sshnet_local_fixture"
TEST = "app::tests::loopback_retry_cycle"


def build_tests():
    result = subprocess.run(
        ["cargo", "test", "--manifest-path", "src-tauri/Cargo.toml", "--locked",
         "--lib", "--no-run", "--message-format=json"],
        cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE,
    )
    executable = None
    for line in result.stdout.splitlines():
        event = json.loads(line)
        if event["reason"] == "compiler-message":
            print(event["message"]["rendered"], file=sys.stderr)
        if (event["reason"] == "compiler-artifact"
                and event["target"]["name"] == "sshnet_share_lib"
                and event["profile"]["test"] and event["executable"]):
            executable = Path(event["executable"])
    result.check_returncode()
    if not executable:
        sys.exit("Cargo did not report the sshnet_share_lib test executable")
    return executable


def private_directory(folder):
    # Restrict the directory before writing anything. Windows OpenSSH checks the ACL.
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    acl = win32security.ACL()
    acl.AddAccessAllowedAceEx(
        win32security.ACL_REVISION, win32con.CONTAINER_INHERIT_ACE | win32con.OBJECT_INHERIT_ACE,
        ntsecuritycon.FILE_ALL_ACCESS, sid,
    )
    win32security.SetNamedSecurityInfo(
        str(folder), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, acl, None,
    )


def prepare_keys(folder):
    private_directory(folder)
    server = asyncssh.generate_private_key("ssh-ed25519")
    client = asyncssh.generate_private_key("ssh-ed25519")
    client.write_private_key(folder / "client")
    client.write_public_key(folder / "client.pub")
    (folder / "known_hosts").write_bytes(b"sshnet-default " + server.export_public_key())
    return server, client.convert_to_public()


def isolated_env(folder, **extra_env):
    root = Path(os.environ["SystemRoot"])
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive", "ComSpec", "OS",
                                      "PATHEXT", "PROCESSOR_ARCHITECTURE", "ProgramFiles",
                                      "ProgramData", "ALLUSERSPROFILE") if k in os.environ}
    env.update({k: str(folder) for k in ("HOME", "USERPROFILE", "TMP", "TEMP", "APPDATA", "LOCALAPPDATA")})
    env.update(PATH=os.pathsep.join(map(str, (root / "System32/OpenSSH", root / "System32", root))),
               HOMEDRIVE=folder.drive, HOMEPATH=str(folder)[2:], USERNAME=USER, **extra_env)
    return env


@contextmanager
def isolated_child(command, folder, **extra_env):
    env = isolated_env(folder, **extra_env)
    # Assign the suspended test process to a job before it can spawn ssh.exe.
    job = win32job.CreateJobObject(None, "sshnet-" + uuid.uuid4().hex)
    child = None
    assigned = False
    try:
        kind = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, kind)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, kind, limits)
        child = subprocess.Popen(command, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                 creationflags=win32con.CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW)
        handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE,
                                      False, child.pid)
        win32job.AssignProcessToJobObject(job, handle)
        assigned = True
        handle.Close()
        psutil.Process(child.pid).resume()
        yield child
    finally:
        try:
            # The desktop app and its ssh.exe child can exit in either order.
            # Wait for the whole isolated job to relinquish its working directory.
            if child is not None:
                if assigned:
                    win32job.TerminateJobObject(job, 1)
                elif child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                deadline = monotonic() + 5
                kind = win32job.JobObjectBasicAccountingInformation
                while win32job.QueryInformationJobObject(job, kind)["ActiveProcesses"]:
                    if monotonic() >= deadline:
                        raise TimeoutError("The test job still has active processes")
                    sleep(.05)
        finally:
            job.Close()


async def run_child(command, folder, ssh_port, forward_port, blackhole):
    env = dict(SSHNET_TEST_KEY=str(folder / "client"), SSHNET_TEST_HOSTS=str(folder / "known_hosts"),
               SSHNET_TEST_PORT=str(ssh_port), SSHNET_TEST_FORWARD_PORT=str(forward_port))
    if blackhole:
        env["SSHNET_TEST_BLACKHOLE"] = "1"
    with isolated_child(command, folder, **env) as child:
        async with asyncio.timeout(180):
            while child.poll() is None:
                await asyncio.sleep(.05)
        return child.returncode


def listen(port):
    sock = socket.socket()
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, port))
        sock.listen(1)
        return sock
    except OSError:
        sock.close()
        raise


def ssh_service(server_key, public_key, forward, on_connect=None, *, process_factory=None):
    class Server(asyncssh.SSHServer):
        def connection_made(self, conn):
            self.conn = conn
            if on_connect:
                on_connect(conn)

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return username == USER and key == public_key

        def server_requested(self, host, port):
            return forward(self.conn, host, port)

    return asyncssh.create_server(
        Server, HOST, 0, config=None, server_host_keys=[server_key],
        gss_host=None, rdns_lookup=False, gss_auth=False, gss_kex=False,
        agent_forwarding=False, password_auth=False, kbdint_auth=False,
        process_factory=process_factory, encoding=None,
    )


async def fixture(command, folder, blackhole):
    server_key, public_key = prepare_keys(folder)
    listener = listen(0)
    forward_port = listener.getsockname()[1]
    events = []
    fault = "blackhole" if blackhole else "disconnect"
    start = monotonic()
    dropped_bytes = 0

    def record(event):
        events.append(event)
        print(f"[loopback] {forward_port} {event} at {monotonic() - start:.2f}s", flush=True)

    def discard(data):
        nonlocal dropped_bytes
        dropped_bytes += len(data)

    def interrupt(conn):
        record(fault)
        if blackhole:
            # Keep reading TCP, silently discard SSH packets including keepalives.
            conn.data_received = discard
        else:
            conn.abort()

    def forward(conn, host, port):
        nonlocal listener
        if (host, port) != (HOST, forward_port):
            record("unexpected address")
            return False
        try:
            listener = listen(port)
        except OSError as error:
            # Windows may report WSAEACCES or WSAEADDRINUSE for exclusive binds.
            if error.winerror not in (10013, 10048) or listener.fileno() == -1:
                raise
            record("busy")
            listener.close()
            return False
        record("listening")
        if len(events) == 2:
            asyncio.get_running_loop().call_later(1, interrupt, conn)
        # Deliberately keep this real socket after disconnect until the next
        # bind fails. No payloads are accepted or forwarded by this fixture.
        return asyncssh.SSHListener()

    try:
        async with await ssh_service(server_key, public_key, forward) as server:
            code = await run_child(command, folder, server.get_port(), forward_port, blackhole)
    finally:
        listener.close()
    if events != ["busy", "listening", fault, "busy", "listening"]:
        sys.exit(f"Unexpected SSH forwarding sequence: {events!r}")
    if blackhole and not dropped_bytes:
        sys.exit("No SSH traffic reached the simulated blackhole")
    return code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, help="Use a prebuilt Rust library test executable")
    parser.add_argument("--blackhole", action="store_true", help="Drop SSH packets until ssh.exe times out")
    args = parser.parse_args()
    exe = (args.exe or build_tests()).resolve(strict=True)
    cmd = [str(exe), "--exact", TEST, "--ignored", "--nocapture"]
    with tempfile.TemporaryDirectory(prefix="sshnet_loopback_") as directory:
        sys.exit(asyncio.run(fixture(cmd, Path(directory), args.blackhole)))
