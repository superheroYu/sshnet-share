"""End-to-end check for tests/run_ssh_app_smoke.py --auto-release on Windows."""

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic

import asyncssh

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ssh_loopback as loop
from ssh_app_smoke import fresh_config


HELPER = Path(__file__).resolve().parents[1] / "src-tauri" / "src" / "lease_helper.py"
TAIL = b"echo received FIN"
PROTOCOLS = {"http": "http", "socks5": "socks5", "standard": "http"}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


async def relay(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def echo(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        # A response generated *after* FIN must still reach the original sender.
        writer.write(TAIL)
        await writer.drain()
    finally:
        writer.close()


def socks_target(port):
    return b"\x05\x01\x00\x01\x7f\x00\x00\x01" + port.to_bytes(2, "big")


def http_target(port):
    return f"CONNECT {loop.HOST}:{port} HTTP/1.1\r\n\r\n".encode()


def proxy(protocol, echo_port, remote):
    async def serve(reader, writer):
        upstream = None
        try:
            if protocol == "http":
                request = await reader.readuntil(b"\r\n\r\n")
                if request != http_target(echo_port):
                    await loop.verify_http_probe(reader, writer, request, remote.app)
                    remote.probes += 1
                    return
                reply = b"HTTP/1.1 200 OK\r\n\r\n"
            else:
                if await reader.readexactly(3) != b"\x05\x01\x00":
                    return
                writer.write(b"\x05\x00")
                await writer.drain()
                if await reader.readexactly(10) != socks_target(echo_port):
                    return
                reply = b"\x05\x00" + socks_target(echo_port)[2:]
            # Never dial a destination taken from the request.
            response, upstream = await asyncio.open_connection(loop.HOST, echo_port)
            writer.write(reply)
            await writer.drain()
            await asyncio.gather(relay(reader, upstream), relay(response, writer))
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
            pass  # The app's TCP probe can exit before a handshake.
        finally:
            if upstream:
                upstream.close()
            writer.close()

    return serve


@asynccontextmanager
async def through(protocol, port, echo_port):
    reader, writer = await asyncio.open_connection(loop.HOST, port)
    try:
        if protocol == "http":
            writer.write(http_target(echo_port))
            require(await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 200 OK\r\n\r\n", "CONNECT failed")
        else:
            writer.write(b"\x05\x01\x00")
            require(await reader.readexactly(2) == b"\x05\x00", "SOCKS greeting failed")
            writer.write(socks_target(echo_port))
            require(await reader.readexactly(10) == b"\x05\x00" + socks_target(echo_port)[2:], "SOCKS CONNECT failed")
        yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


async def round_trip(protocol, port, echo_port, size=1_048_613):
    async with through(protocol, port, echo_port) as (reader, writer):
        payload = os.urandom(size)

        async def send():
            writer.write(payload)
            await writer.drain()
            writer.write_eof()

        _, answer = await asyncio.gather(send(), reader.read())
        require(answer == payload + TAIL, f"{protocol} corrupted a {size}-byte transfer or lost the half-close")


class Helper:
    def __init__(self, session):
        self.session = session
        self.connection = session.get_extra_info("connection")
        self.process = None
        self.dropped = 0
        self.blackhole = False
        self.sent_eof = False

    def lose_network(self):
        # Suppress incoming packets even if the SSH transport itself times out.
        self.blackhole = True

        def discard(data):
            self.dropped += len(data)

        self.connection.data_received = discard

    async def input(self):
        try:
            while data := await self.session.stdin.read(65536):
                if not self.blackhole:
                    self.process.stdin.write(data)
                    await self.process.stdin.drain()
        except (ConnectionError, asyncssh.Error):
            pass
        finally:
            # Simulate the lost client without letting EOF release the listener.
            if not self.blackhole:
                self.sent_eof = True
                self.process.stdin.close()

    async def output(self, source, target):
        while data := await source.read(65536):
            if self.blackhole:
                self.dropped += len(data)
            elif not self.connection.is_closed():
                try:
                    target.write(data)
                    await target.drain()
                except (ConnectionError, asyncssh.Error):
                    pass

    async def run(self, script, port):
        pipe = asyncio.subprocess.PIPE
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", "-u", str(script), str(port),
            stdin=pipe, stdout=pipe, stderr=pipe, cwd=script.parent,
            env=loop.isolated_env(script.parent), creationflags=subprocess.CREATE_NO_WINDOW,
        )
        proc = self.process
        feed = asyncio.create_task(self.input())
        try:
            await asyncio.gather(self.output(proc.stdout, self.session.stdout),
                                 self.output(proc.stderr, self.session.stderr), proc.wait())
            if not self.connection.is_closed():
                self.session.exit(proc.returncode)
        finally:
            feed.cancel()
            await asyncio.gather(feed, return_exceptions=True)
            proc.stdin.close()
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


class Remote:
    def __init__(self, folder, ports):
        self.app = None
        self.probes = 0
        self.script = folder / HELPER.name
        source = HELPER.read_bytes()
        self.script.write_bytes(source)
        blob = base64.b64encode(source).decode("ascii")
        self.commands = {
            f"""python3 -I -B -u -c 'import base64;exec(base64.b64decode("{blob}"))' {port}""": port
            for name, port in ports.items() if name != "standard"
        }
        self.standard = ports["standard"]
        self.runs = {port: [] for port in ports.values()}
        self.tasks = []
        self.rejected = False
        self.interrupt_next = False
        self.interrupted = None

    def connected(self, conn):
        if self.interrupt_next:
            self.interrupt_next = False
            self.interrupted = conn
            conn._transport.write(b"SSH-1.5-loopback-test\r\n")

    def forward(self, conn, host, port):
        # Only the standard profile may use native SSH reverse forwarding.
        if (host, port) != (loop.HOST, self.standard):
            self.rejected = True
            return False
        self.runs[port].append(conn)
        return True

    async def dispatch(self, session):
        # Match the entire command, then use the local source snapshot. No shell,
        # evaluation of received text, arbitrary arguments or user-selected ports.
        port = self.commands.get(session.command)
        if port is None:
            self.rejected = True
            session.exit(1)
            return
        helper = Helper(session)
        self.runs[port].append(helper)
        task = asyncio.create_task(helper.run(self.script, port))
        self.tasks.append(task)
        await asyncio.shield(task)

    async def until(self, condition, message, timeout=25):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            require(not self.rejected, "Unexpected command or helper bytes")
            for task in self.tasks:
                if task.done():
                    task.result()
            if result := condition():
                return result
            await asyncio.sleep(.05)
        raise TimeoutError(message)

    async def shutdown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def seed(config, proxies, ports, ssh_port, host_key):
    profiles = [
        dict(id=name, name=name, authMethod="key",
             tunnelMode="standard" if name == "standard" else "autoRelease",
             sshHost=loop.HOST, sshPort=ssh_port, sshUser=loop.USER, privateKeyPath="client",
             localProxyHost=loop.HOST, localProxyPort=proxies[PROTOCOLS[name]], localProxyProtocol=PROTOCOLS[name],
             remoteBindHost=loop.HOST, remoteProxyPort=port, connectTimeoutSeconds=5,
             reconnectEnabled=True, reconnectIntervalSeconds=3)
        for name, port in ports.items()
    ]
    (config / "profiles.json").write_text(json.dumps(profiles), encoding="utf-8")
    (config / "resume.json").write_text(json.dumps(list(ports)), encoding="utf-8")
    (config / "known_hosts").write_bytes(b"".join(
        f"sshnet-{name} ".encode() + host_key.export_public_key() for name in ports
    ))


async def exercise(command, folder, config, remote, ports, blocker, echo_port):
    start = monotonic()
    http, socks = ports["http"], ports["socks5"]
    stamps = dict.fromkeys(ports, 0)

    def report(event):
        print(f"[auto-release] {monotonic() - start:.2f}s {event}", flush=True)

    async def ready(name):
        def check():
            require(app.poll() is None, "The test app exited early")
            profiles = loop.read_live_json(config / "profiles.json")
            stamp = next(p.get("lastConnectedAt") for p in profiles if p["id"] == name)
            if stamp and stamp > stamps[name]:
                stamps[name] = stamp
                return remote.runs[ports[name]][-1]

        helper = await remote.until(check, f"Expected a new {name} connection")
        report(f"{name} listening on {ports[name]}")
        return helper

    async def traffic():
        async with asyncio.timeout(30):
            await asyncio.gather(*(round_trip(PROTOCOLS[name], port, echo_port)
                                   for name, port in ports.items() for _ in range(3)))
        report("nine concurrent binary transfers and half-closes verified across both modes")

    with loop.isolated_child(command, folder) as app:
        remote.app = app
        peer = await ready("socks5")
        standard = await ready("standard")
        await remote.until(lambda: remote.runs[http] and remote.runs[http][0].process
                           and remote.runs[http][0].process.returncode is not None,
                           "Expected a failed bind to the occupied port")
        require(blocker.getsockname()[1] == http, "Another listener was displaced")
        report(f"independent listener retained port {http}")
        blocker.close()
        active = await ready("http")
        require(remote.probes >= 3, "Expected verified HTTP probes for both profiles and the bind retry")
        await traffic()
        async with (
            through("socks5", socks, echo_port) as socks_stream,
            through("http", ports["standard"], echo_port) as standard_stream,
        ):
            async def ping():
                for reader, writer in (socks_stream, standard_stream):
                    token = os.urandom(128)
                    writer.write(token)
                    await writer.drain()
                    require(await asyncio.wait_for(reader.readexactly(len(token)), 5) == token,
                            "An unaffected profile's open connection was disrupted")

            await ping()
            active.connection.abort()
            await asyncio.wait_for(active.process.wait(), 8)
            report("explicit disconnect released the helper")
            active = await ready("http")
            await ping()
            await round_trip("http", http, echo_port)
            active.lose_network()
            lost = monotonic()
            report("dropping SSH input and keeping the helper's stdin open")
            while active.process.returncode is None:
                await ping()
                require(monotonic() - lost < 80, "Lease did not expire within 80 seconds")
                await asyncio.sleep(.25)
            elapsed = monotonic() - lost
            require(active.dropped > 0 and 48 <= elapsed <= 68 and not active.sent_eof
                    and active.process.returncode == 1,
                    f"Unexpected lease expiry after {elapsed:.2f}s")
            with loop.listen(http):
                report(f"rebound the original port after {elapsed:.2f}s without client EOF")
            await ready("http")
            await ping()
            require(remote.runs[socks] == [peer], "The unaffected profile was restarted")
            require(remote.runs[ports["standard"]] == [standard], "Standard SSH connection restarted")
            report("SOCKS5 and standard HTTP streams survived the outage")
        await traffic()
        report("terminating the app with all three tunnels active")
    await asyncio.wait_for(standard.wait_closed(), 10)
    await remote.until(lambda: all(task.done() for task in remote.tasks), "Helper leaked on exit", 10)
    require(set(loop.read_live_json(config / "resume.json")) == set(ports), "Resume IDs lost")
    previous_probes = remote.probes
    with loop.isolated_child(command, folder) as app:
        remote.app = app
        active = await ready("http")
        peer = await ready("socks5")
        standard = await ready("standard")
        require(remote.probes >= previous_probes + 2, "Restart bypassed HTTP verification")
        # Wait until all three profiles are up so only HTTP needs a handshake.
        remote.interrupt_next = True
        active.connection.abort()
        await remote.until(lambda: remote.interrupted and remote.interrupted.is_closed(),
                           "Expected the first HTTP recovery handshake to fail")
        report("interrupted one HTTP recovery handshake after restart")
        await asyncio.sleep(1)  # Inspect the saved IDs before the 3-second retry.
        require(set(loop.read_live_json(config / "resume.json")) == set(ports),
                "A failed SSH handshake removed an active recovery record")
        await ready("http")
        require(not peer.connection.is_closed() and not standard.is_closed(),
                "An unrelated profile disconnected during handshake recovery")
        await traffic()
    await asyncio.wait_for(standard.wait_closed(), 10)
    await remote.until(lambda: all(task.done() for task in remote.tasks), "Helper leaked after restart", 10)
    for port in ports.values():
        with loop.listen(port):
            report(f"rebound {port} after final shutdown")


async def main(command, folder, config):
    host_key, public = loop.prepare_keys(folder)
    with loop.listen(0) as blocker, loop.listen(0) as spare, loop.listen(0) as standard:
        ports = {"http": blocker.getsockname()[1], "socks5": spare.getsockname()[1],
                 "standard": standard.getsockname()[1]}
        remote = Remote(folder, ports)
        async with asyncio.timeout(200), await asyncio.start_server(echo, loop.HOST, 0) as target:
            endpoint = target.sockets[0].getsockname()[1]
            async with (
                await asyncio.start_server(proxy("http", endpoint, remote), loop.HOST, 0) as http,
                await asyncio.start_server(proxy("socks5", endpoint, remote), loop.HOST, 0) as socks,
                await loop.ssh_service(host_key, public, remote.forward, remote.connected,
                                       process_factory=remote.dispatch) as ssh,
            ):
                proxies = {"http": http.sockets[0].getsockname()[1], "socks5": socks.sockets[0].getsockname()[1]}
                seed(config, proxies, ports, ssh.get_port(), host_key)
                spare.close()
                standard.close()
                try:
                    await exercise(command, folder, config, remote, ports, blocker, endpoint)
                finally:
                    await remote.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--identifier", required=True)
    args = parser.parse_args()
    exe = args.exe.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="sshnet_release_") as temp:
        directory = fresh_config(exe, args.identifier, Path(temp))
        asyncio.run(main([str(exe), "--sshnet-startup"], Path(temp), directory))
