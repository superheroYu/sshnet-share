"""Check configured HTTP proxy trust in both modes using a disposable Windows smoke build."""

import argparse
import asyncio
from collections import Counter
from contextlib import AsyncExitStack, ExitStack
import json
import os
from pathlib import Path
import re
import sys
import tempfile

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_app as va  # noqa: E402

HOST, loop, require = va.HOST, va.loop, va.require
# Omitting allowUnverifiedProxy exercises the safe default for existing profiles.
CASES = {"verified": (200, False), "blocked404": (404, True)}
for code in (200, 403, 407, 502, 503):
    CASES[f"blocked{code}"] = (code, False)
    CASES[f"trusted{code}"] = (code, True)
ALLOWED = {"verified"} | {name for name in CASES if name.startswith("trusted")}
CONNECT = re.compile(rb"CONNECT 127\.0\.0\.1:([0-9]+) HTTP/1\.1\r\nHost: 127\.0\.0\.1:\1\r\n\r\n")


def owns_listener(pid, port):
    """Never dial an address from a CONNECT request without verifying ownership."""
    proc = psutil.Process(pid)
    sockets = proc.net_connections if hasattr(proc, "net_connections") else proc.connections
    return any(item.status == psutil.CONN_LISTEN and (item.laddr.ip, item.laddr.port) == (HOST, port)
               for item in sockets(kind="tcp4"))


class Remote(va.Remote):
    """Permit only the requested mode, ports and exact helper command."""

    def __init__(self, folder, ports, mode):
        allowed = {ports[name] for name in ALLOWED}
        super().__init__(folder, allowed if mode == "autoRelease" else ())
        self.standard = allowed if mode == "standard" else set()
        self.forwarded = []

    def forward(self, conn, host, port):
        if host != HOST or port not in self.standard or port in self.forwarded:
            return super().forward(conn, host, port)
        self.forwarded.append(port)
        return True  # AsyncSSH binds the actual reverse-forward listener.


class Matrix:
    def __init__(self, mode, folder):
        self.mode = mode
        self.folder = folder
        self.probes = Counter()
        self.transfers = Counter()
        self.errors = []
        self.local = {}
        self.ports = {}

    async def serve(self, name, reader, writer):
        try:
            async with asyncio.timeout(10):
                head = await reader.readuntil(b"\r\n\r\n")
                code, _ = CASES[name]
                probe = CONNECT.fullmatch(head)
                if probe:
                    self.probes[name] += 1
                    extra = b'Proxy-Authenticate: Basic realm="fixture"\r\n' if code == 407 else b""
                    writer.write(f"HTTP/1.1 {code} Test\r\n".encode() + extra + b"\r\n")
                    await writer.drain()
                    if code == 200:
                        challenge = await reader.readexactly(16)
                        if name == "verified":
                            port = int(probe[1])
                            require(owns_listener(self.app.pid, port), "Probe target is not the test app")
                            source, target = await asyncio.open_connection(HOST, port)
                            try:
                                target.write(challenge)
                                await target.drain()
                                reply = await source.readexactly(16)
                                require(reply != challenge, "Expected a fresh reverse challenge")
                                writer.write(reply)
                            finally:
                                target.close()
                        else:
                            writer.write(challenge)  # A fake 2xx which merely echoes its input.
                        await writer.drain()
                        # A failed challenge leaves unread echo bytes at the
                        # client. Let Winsock report that reset before closing.
                        if name != "verified":
                            try:
                                require(not await reader.read(1), "Unexpected second probe payload")
                            except ConnectionResetError:
                                pass
                    return

                # No DNS or upstream connection. The data fixture only accepts a
                # single synthetic destination, and dummy credentials for 407.
                auth = va.AUTH + b"\r\n" if code == 407 else b""
                require(head == b"CONNECT echo.test:1 HTTP/1.1\r\n" + auth + b"\r\n",
                        "Unexpected request or credentials")
                require(name in ALLOWED, "Blocked endpoint received forwarded traffic")
                self.transfers[name] += 1
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await va.behave("echo.test", reader, writer, {})
        except Exception as error:
            self.errors.append((name, repr(error)))
        finally:
            writer.close()

    def trap(self, reader, writer):
        self.errors.append("The app contacted an unconfigured HTTP_PROXY candidate")
        writer.close()

    def seed(self, ssh_port, host_key):
        profiles = []
        for name, (_, trusted) in CASES.items():
            profile = dict(id=name, name=name, authMethod="key", tunnelMode=self.mode,
                           sshHost=HOST, sshPort=ssh_port, sshUser=loop.USER, privateKeyPath="client",
                           localProxyHost=HOST, localProxyPort=self.local[name], localProxyProtocol="http",
                           remoteBindHost=HOST, remoteProxyPort=self.ports[name], connectTimeoutSeconds=5,
                           reconnectEnabled=True, reconnectIntervalSeconds=3)
            if trusted:
                profile = loop.authorize_http(profile)
            profiles.append(profile)
        (self.config / "profiles.json").write_text(json.dumps(profiles), encoding="utf-8")
        (self.config / "resume.json").write_text(json.dumps(list(CASES)), encoding="utf-8")
        (self.config / "known_hosts").write_bytes(b"".join(
            f"sshnet-{name} ".encode() + host_key.export_public_key() for name in CASES))

    def check(self):
        require(self.app.poll() is None, "Isolated app exited early")
        require(not self.errors, f"Bad proxy request: {self.errors}")
        require(not self.remote.unexpected, f"Unexpected SSH request: {self.remote.unexpected}")

    async def verify(self):
        while True:
            self.check()
            await asyncio.sleep(.15)
            profiles = loop.read_live_json(self.config / "profiles.json")
            resume = loop.read_live_json(self.config / "resume.json")
            started = {p["id"] for p in profiles if p.get("lastConnectedAt")}
            require(started <= ALLOWED, f"Unverified endpoints exposed: {started - ALLOWED}")
            if started == ALLOWED and set(resume) == ALLOWED | {"blocked502", "blocked503"}:
                break
        require({p["id"]: p["localProxyPort"] for p in profiles} == self.local, "Saved ports changed")
        require(set(self.probes) == set(CASES) and
                all(n == 1 or k in {"blocked502", "blocked503"} for k, n in self.probes.items()),
                f"Missing or repeated probes: {self.probes}")
        stats = dict(rounds=0, bytes=0)
        for name in sorted(ALLOWED):
            port = self.ports[name]
            if self.mode == "standard":
                require(port in self.remote.forwarded, f"No native reverse forward for {name}")
                owner = os.getpid()
            else:
                links = self.remote.links[port]
                require(len(links) == 1, f"Unexpected helper count for {name}")
                owner = links[0].proc.pid
            require(owns_listener(owner, port), f"Unexpected listener owner for {name}")
            await asyncio.wait_for(va.echo_round("http", port, 65536, stats, auth=name == "trusted407"), 8)
            require(self.transfers[name] == 1, f"Traffic bypassed the configured endpoint {name}")
        self.check()
        require(self.remote.connections == len(ALLOWED), "Unexpected SSH connections")
        require(self.transfers == Counter(ALLOWED), f"Unexpected data routing: {self.transfers}")
        va.log(f"PASS {self.mode}: {len(CASES)} profiles, {len(ALLOWED)} exact-port 64 KiB SHA-256 "
               "echoes with half-close, blocked endpoints opened no SSH connections, decoy untouched")

    async def run(self, exe, identifier):
        host_key, public = loop.prepare_keys(self.folder)
        self.config = va.fresh_config(exe, identifier, self.folder)
        async with AsyncExitStack() as stack:
            trap = await stack.enter_async_context(await asyncio.start_server(self.trap, HOST, 0))
            decoy = f"http://{HOST}:{trap.sockets[0].getsockname()[1]}"
            for name in CASES:
                server = await stack.enter_async_context(await asyncio.start_server(
                    lambda r, w, name=name: self.serve(name, r, w), HOST, 0))
                self.local[name] = server.sockets[0].getsockname()[1]
            # Reserve distinct remote ports until the SSH server has its own port.
            with ExitStack() as reservations:
                for name in CASES:
                    self.ports[name] = reservations.enter_context(loop.listen(0)).getsockname()[1]
                self.remote = Remote(self.folder, self.ports, self.mode)
                stack.push_async_callback(self.remote.shutdown)
                ssh = await stack.enter_async_context(await loop.ssh_service(
                    host_key, public, self.remote.forward, self.remote.connected,
                    process_factory=self.remote.dispatch))
                self.seed(ssh.get_port(), host_key)
            with loop.isolated_child([str(exe), "--sshnet-startup"], self.folder, HTTP_PROXY=decoy) as self.app:
                try:
                    await asyncio.wait_for(self.verify(), 60)
                except Exception:
                    va.log(f"{self.mode}: probes={self.probes}, transfers={self.transfers}, errors={self.errors}")
                    va.Bench.dump_log(self, limit=16)
                    raise


async def main(args):
    exe = args.exe.resolve(strict=True)
    # Older builds may scan real proxy ports on failure. Never start one here.
    require("无法验证 HTTP CONNECT 转发".encode() in exe.read_bytes(), "Expected the bidirectional HTTP probe policy")
    for mode in ("standard", "autoRelease"):
        with tempfile.TemporaryDirectory(prefix="sshnet_proxy_") as temp:
            # Include listener teardown in the watchdog on Windows.
            async with asyncio.timeout(80):
                await Matrix(mode, Path(temp)).run(exe, args.identifier)
    va.log("PASS both modes and test fixture cleanup")


if __name__ == "__main__":
    if sys.platform != "win32":
        sys.exit("Windows with the isolated smoke build is required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--identifier", required=True)
    asyncio.run(main(parser.parse_args()))
