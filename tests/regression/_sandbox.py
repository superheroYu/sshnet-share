"""Private OpenSSH fixture shared by real_e2e and exit_probe.

Only the endpoints defined below can cross the test pipe. The Linux side
runs from two read-only files inside an unprivileged Bubblewrap sandbox.
"""

import asyncio
import base64
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
from time import monotonic

HOST = "127.0.0.1"
FRAME = struct.Struct("!cII")
HOME = Path("/tmp/probe")
SERVERS = {"normal": 22001, "notfound": 22002, "denied": 22003}
EXIT_CASES = {
    "sh -c 'echo ready >&2; exit 7'", "sh -c 'exit 137'", "sh -c 'echo Killed >&2; exit 137'",
    "true", "sh -c 'echo some other failure >&2; exit 3'", "sh -c 'sleep 1.5; exit 1'",
}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def expected(port):
    data = base64.b64encode(Path("/helper.py").read_bytes()).decode("ascii")
    return f"""python3 -I -B -u -c 'import base64;exec(base64.b64decode("{data}"))' {port}"""


def guard(mode, port):
    command = os.environ.get("SSH_ORIGINAL_COMMAND")
    if mode == "exit":
        require(command in EXIT_CASES, "Unexpected exit probe")
    else:
        require(command == expected(port), "Unexpected helper command or helper source")
        if mode == "normal":
            (HOME / "helper.pid").write_text(str(os.getpid()))
        elif mode == "notfound":
            os.environ["PATH"] = "/unavailable"
        elif mode == "denied":
            os.environ["PATH"] = str(HOME / "blocked")
        else:
            raise RuntimeError("Unknown sandbox mode")
        command = "exec " + command
    os.execv("/bin/dash", ["dash", "-c", command])


def start_sshd(mode, port, data_port):
    config = HOME / f"sshd_{mode}.conf"
    config.write_text(f"""Port {port}
ListenAddress 127.0.0.1
HostKey {HOME}/host
AuthorizedKeysFile {HOME}/allowed
PidFile none
UsePAM no
UseDNS no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AllowUsers probe
DisableForwarding yes
PermitTTY no
PermitUserEnvironment no
PrintMotd no
PrintLastLog no
LogLevel ERROR
ForceCommand /usr/bin/python3 -I -B /bridge.py guard {mode} {data_port}
""")
    return subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(config)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def connections(port, state):
    # This /proc is mounted after creating private PID and network namespaces.
    local = f"0100007F:{port:04X}"
    return sum(row[1] == local and row[3] == state
               for row in (line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:]))


def send(kind, sid, data=b""):
    view = memoryview(FRAME.pack(kind, sid, len(data)) + data)
    while view:
        sent = sys.stdout.buffer.write(view)
        require(sent, "Private bridge write interrupted")
        view = view[sent:]
    sys.stdout.buffer.flush()


async def child(public_key, test, port):
    require(os.getpid() <= 3 and {name for _, name in socket.if_nameindex()} == {"lo"},
            "Private process and network namespaces are required")
    require(test in ("exit", "app") and 1024 <= port <= 65535 and port not in SERVERS.values(),
            "Invalid local test setup")
    require(re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]{64,128}", public_key), "Invalid fixture key")
    os.umask(0o077)
    HOME.mkdir()
    (HOME / "blocked").mkdir()
    (HOME / "blocked/python3").touch(mode=0o600)
    (HOME / "allowed").write_text(public_key + "\n")
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(HOME / "host")],
                   check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    servers = SERVERS if test == "app" else {"normal": SERVERS["normal"]}
    targets = {**servers, "data": port} if test == "app" else servers
    daemons, clients, jobs = [], {}, set()
    frozen = None

    async def reply(sid, reader, writer):
        try:
            while data := await reader.read(65536):
                send(b"D", sid, data)
        except ConnectionError:
            pass
        finally:
            clients.pop(sid, None)
            writer.close()
            send(b"F", sid)

    try:
        for mode, endpoint in servers.items():
            daemons.append(start_sshd(mode if test == "app" else "exit", endpoint, port))
        deadline = monotonic() + 10
        while not all(connections(p, "0A") for p in servers.values()):
            require(all(d.poll() is None for d in daemons) and monotonic() < deadline, "Private sshd startup failed")
            await asyncio.sleep(.05)
        while header := await asyncio.to_thread(sys.stdin.buffer.read, FRAME.size):
            kind, sid, size = FRAME.unpack(header)
            require(size <= 65536, "Invalid size")
            data = await asyncio.to_thread(sys.stdin.buffer.read, size) if size else b""
            require(len(data) == size, "Truncated frame")
            if kind == b"Q" and sid == 0:
                if data == b"ready":
                    result = " ".join((HOME / "host.pub").read_text().split()[:2])
                elif data == b"listening":
                    result = bool(connections(port, "0A"))
                elif data == b"sessions":
                    result = connections(SERVERS["normal"], "01")
                elif data == b"freeze" and test == "app" and frozen is None:
                    pid = int((HOME / "helper.pid").read_text())
                    require(pid > 1, "Missing helper")
                    frozen = os.pidfd_open(pid)
                    # The pidfd pins only this sandbox's verified helper, even on PID reuse.
                    argv = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
                    require(len(argv) == 7 and os.path.basename(argv[0]) == b"python3"
                            and argv[1:5] == [b"-I", b"-B", b"-u", b"-c"]
                            and argv[5] == expected(port).split("'")[1].encode() and argv[6] == str(port).encode(),
                            "Unrecognized sandbox helper")
                    signal.pidfd_send_signal(frozen, signal.SIGSTOP)
                    result = True
                elif data == b"resume" and frozen is not None:
                    signal.pidfd_send_signal(frozen, signal.SIGCONT)
                    os.close(frozen)
                    frozen = None
                    result = True
                else:
                    raise RuntimeError("Invalid test command")
                send(b"Q", 0, json.dumps(result).encode())
            elif kind == b"O":
                require(len(clients) < 32 and sid not in clients, "Test socket bound exceeded")
                try:
                    pair = await asyncio.open_connection(HOST, targets[data.decode("ascii")])
                except OSError:
                    send(b"F", sid)
                    continue
                clients[sid] = pair[1]
                task = asyncio.create_task(reply(sid, *pair))
                jobs.add(task)
                task.add_done_callback(jobs.discard)
            elif sid in clients:
                writer = clients[sid]
                with suppress(ConnectionError, OSError):
                    if kind == b"D":
                        writer.write(data)
                        await writer.drain()
                    elif kind == b"F":
                        writer.write_eof()
    finally:
        if frozen is not None:
            os.close(frozen)
        for writer in list(clients.values()):
            writer.close()
        for daemon in daemons:
            if daemon.poll() is None:
                daemon.terminate()
        for daemon in daemons:
            daemon.wait(5)


class Sandbox:
    """Loopback endpoints on Windows. A single owned WSL child carries all traffic."""

    def __init__(self, public_key, test="app"):
        self.key = public_key
        self.test = test
        self.listeners = {}
        self.ports = {}
        self.clients = {}
        self.serial = 0
        self.responses = asyncio.Queue()
        self.process = None
        self.reader = None

    async def __aenter__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sshnet_sandbox_")
        try:
            from ssh_loopback import isolated_env
            root = Path(__file__).resolve().parents[2]
            endpoints = ["normal", "notfound", "denied", "data"] if self.test == "app" else ["normal"]
            for endpoint in endpoints:
                listener = await asyncio.start_server(self.handler(endpoint), HOST, 0)
                self.listeners[endpoint] = listener
                self.ports[endpoint] = listener.sockets[0].getsockname()[1]
            script = Path(__file__).with_name("sshd_sandbox.sh").read_text(encoding="utf-8")
            wsl = Path(os.environ["SystemRoot"]) / "System32/wsl.exe"
            self.process = await asyncio.create_subprocess_exec(
                str(wsl), "-d", "Ubuntu-22.04", "--cd", str(root), "--exec", "/bin/sh", "-c", script,
                "sshd_sandbox.sh", self.key, self.test, str(self.ports.get("data", 23001)),
                env=isolated_env(Path(self.temp.name)), cwd=self.temp.name,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.reader = asyncio.create_task(self.receive())
            self.host_public = await self.control("ready")
            require(re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]{64,128}", self.host_public), "No test host key")
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def push(self, kind, sid, data=b""):
        self.process.stdin.write(FRAME.pack(kind, sid, len(data)) + data)
        await self.process.stdin.drain()

    async def control(self, command):
        await self.push(b"Q", 0, command.encode("ascii"))
        result = await asyncio.wait_for(self.responses.get(), 25)
        require(result is not None, "Private WSL test server ended or isolation is unavailable")
        return result

    def handler(self, endpoint):
        async def relay(reader, writer):
            if self.process is None or len(self.clients) >= 32:
                writer.close()
                return
            self.serial += 1
            sid = self.serial
            self.clients[sid] = writer
            try:
                await self.push(b"O", sid, endpoint.encode("ascii"))
                while data := await reader.read(65536):
                    await self.push(b"D", sid, data)
                await self.push(b"F", sid)
            except (OSError, RuntimeError):
                self.clients.pop(sid, None)
                writer.close()
        return relay

    async def receive(self):
        try:
            while True:
                raw = await self.process.stdout.readexactly(FRAME.size)
                kind, sid, size = FRAME.unpack(raw)
                require(size <= 65536, "Invalid sandbox response")
                data = await self.process.stdout.readexactly(size)
                if kind == b"Q":
                    self.responses.put_nowait(json.loads(data))
                elif kind == b"F":
                    writer = self.clients.pop(sid, None)
                    if writer:
                        writer.close()
                elif sid in self.clients:
                    writer = self.clients[sid]
                    try:
                        writer.write(data)
                        await writer.drain()
                    except OSError:
                        writer.close()
        except asyncio.IncompleteReadError:
            pass
        finally:
            self.responses.put_nowait(None)
            for writer in list(self.clients.values()):
                writer.close()

    async def __aexit__(self, *_):
        for listener in self.listeners.values():
            listener.close()
        for writer in list(self.clients.values()):
            writer.close()
        try:
            if self.process:
                self.process.stdin.close()
                try:
                    await asyncio.wait_for(self.process.wait(), 12)
                except TimeoutError:
                    self.process.kill()
                    await self.process.wait()
                    raise
                require(self.process.returncode == 0, f"Sandbox exit {self.process.returncode}")
            if self.reader:
                await self.reader
        finally:
            self.temp.cleanup()


if __name__ == "__main__":
    require(os.name == "posix" and os.geteuid() != 0 and Path(__file__) == Path("/bridge.py"),
            "Launch only through the test sandbox")
    if sys.argv[1] == "guard":
        guard(sys.argv[2], int(sys.argv[3]))
    elif sys.argv[1] == "child":
        asyncio.run(child(sys.argv[2], sys.argv[3], int(sys.argv[4])))
    else:
        sys.exit("Unknown sandbox operation")
