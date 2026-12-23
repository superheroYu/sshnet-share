"""Run the ignored Windows OpenSSH retry test. See docs/ssh-loopback.md."""

import argparse
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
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
HTTP_PROBE = re.compile(rb"CONNECT 127\.0\.0\.1:([1-9][0-9]{0,4}) HTTP/1\.1\r\nHost: 127\.0\.0\.1:\1\r\n\r\n")


def authorize_http(profile):
    """Use only for a test that explicitly exercises the per-endpoint exception."""
    if profile["localProxyProtocol"] != "http" or profile["localProxyHost"] != HOST:
        raise ValueError("Only a loopback HTTP fixture can request an exception")
    fields = ("id", "localProxyHost", "localProxyPort", "localProxyProtocol", "sshHost",
              "sshPort", "sshUser", "remoteBindHost", "remoteProxyPort")
    return dict(profile, allowUnverifiedProxy=True,
                unverifiedProxyScope={key: profile[key] for key in fields})


def _owns_probe_sockets(app, client, proxy, port, peer=None):
    """Bind both halves of a probe to the live test app, including after connect."""
    if app is None or app.poll() is not None or "--sshnet-startup" not in app.args:
        return False
    try:
        proc = psutil.Process(app.pid)
        connections = proc.net_connections if hasattr(proc, "net_connections") else proc.connections
        sockets = connections(kind="tcp4")
    except psutil.Error:
        return False
    target = (HOST, port)
    requested = any(s.status == psutil.CONN_ESTABLISHED and s.laddr == client and s.raddr == proxy
                    for s in sockets)
    if peer is None:
        owned = any(s.status == psutil.CONN_LISTEN and s.laddr == target for s in sockets)
    else:
        owned = any(s.status == psutil.CONN_ESTABLISHED and s.laddr == target and s.raddr == peer
                    for s in sockets)
    return requested and owned and app.poll() is None


async def verify_http_probe(reader, writer, head, app):
    """Relay just two 16-byte challenges, never a client-specified byte stream."""
    probe = HTTP_PROBE.fullmatch(head)
    client, proxy = writer.get_extra_info("peername"), writer.get_extra_info("sockname")
    if not probe or client[0] != HOST or proxy[0] != HOST or not 1024 <= int(probe[1]) <= 65535:
        raise ConnectionRefusedError("Unexpected HTTP verification request")
    port = int(probe[1])
    async with asyncio.timeout(5):
        if not await asyncio.to_thread(_owns_probe_sockets, app, client, proxy, port):
            raise ConnectionRefusedError("Probe endpoints do not belong to the isolated app")
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        nonce = await reader.readexactly(16)
        remote, tunnel = await asyncio.open_connection(HOST, port)
        try:
            peer = tunnel.get_extra_info("sockname")
            if not await asyncio.to_thread(_owns_probe_sockets, app, client, proxy, port, peer):
                raise ConnectionRefusedError("Probe peer changed during connection")
            tunnel.write(nonce)
            await tunnel.drain()
            reply = await remote.readexactly(16)
            if reply == nonce:
                raise ConnectionRefusedError("Received only a challenge echo")
            writer.write(reply)
            await writer.drain()
        finally:
            tunnel.close()


def read_live_json(path, timeout=0.4):
    """Retry only a transient Windows sharing/rename race, never malformed JSON."""
    end = monotonic() + timeout
    while True:
        try:
            return json.loads(path.read_bytes())
        except (PermissionError, FileNotFoundError):
            remaining = end - monotonic()
            if remaining <= 0:
                raise
            sleep(min(remaining, 0.01))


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
def isolated_child(command, folder, *, pipes=False, **extra_env):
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
        io = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) if pipes else dict(stdin=subprocess.DEVNULL)
        child = subprocess.Popen(command, cwd=folder, env=env, **io,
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
                if pipes:
                    for pipe in (child.stdin, child.stdout, child.stderr):
                        pipe.close()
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
