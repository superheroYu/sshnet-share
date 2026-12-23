"""Independent app-level checks. Windows disposable smoke build only.

Drives the disposable smoke build produced by tests/run_ssh_app_smoke.py (real
scheduler, real Windows ssh.exe, real helper bytes) against a loopback AsyncSSH
server. Nothing here touches the installed app, the real network or any server.

See tests/regression/README.md for isolation, scenarios and timing.
"""

import argparse
import asyncio
import base64
import hashlib
import json
import os
import random
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from time import monotonic

import asyncssh
import psutil

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
import ssh_loopback as loop  # noqa: E402
from ssh_app_smoke import fresh_config  # noqa: E402

HOST = loop.HOST
BLOB = base64.b64encode((ROOT / "src-tauri" / "src" / "lease_helper.py").read_bytes()).decode("ascii")
CODE = f'import base64;exec(base64.b64decode("{BLOB}"))'
TAIL = b"|sent-after-fin|"
AUTH = b"Proxy-Authorization: Basic " + base64.b64encode(b"fixture:local")
SOCKS_AUTH = b"\x01\x07fixture\x05local"
T0 = monotonic()


def log(message):
    print(f"[{monotonic() - T0:7.2f}s] {message}", flush=True)


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


# ---------------------------------------------------------------- remote side
class Link:
    """One SSH exec session running the real helper, with controllable faults."""

    def __init__(self, session, port, folder):
        self.session = session
        self.conn = session.get_extra_info("connection")
        self.port = port
        self.folder = folder
        self.proc = None
        self.up_rate = None      # bytes/s limit for client -> helper
        self.drop_up = False     # discard client -> helper bytes, transport stays healthy
        self.up = self.down = 0
        self.started = monotonic()
        self.exited = None
        self.client_gone = None
        self.frozen = None

    async def pump_up(self):
        try:
            while True:
                data = await self.session.stdin.read(4096 if self.up_rate else 65536)
                if not data:
                    break
                if self.drop_up:
                    continue
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
                self.up += len(data)
                if self.up_rate:
                    await asyncio.sleep(len(data) / self.up_rate)
        except (ConnectionError, asyncssh.Error, OSError):
            pass
        finally:
            self.client_gone = monotonic()
            try:
                self.proc.stdin.close()   # what sshd does when the client goes away
            except Exception:
                pass

    async def pump_down(self, source, target, count):
        while data := await source.read(65536):
            if count:
                self.down += len(data)
            if self.conn.is_closed():
                continue
            try:
                target.write(data)
                await target.drain()
            except (ConnectionError, asyncssh.Error, OSError):
                pass

    async def run(self):
        pipe = asyncio.subprocess.PIPE
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", "-u", "-c", CODE, str(self.port),
            stdin=pipe, stdout=pipe, stderr=pipe, cwd=self.folder,
            env=loop.isolated_env(self.folder), creationflags=subprocess.CREATE_NO_WINDOW,
        )
        up = asyncio.create_task(self.pump_up())
        try:
            await asyncio.gather(self.pump_down(self.proc.stdout, self.session.stdout, True),
                                 self.pump_down(self.proc.stderr, self.session.stderr, False),
                                 self.proc.wait())
            self.exited = monotonic()
            if not self.conn.is_closed():
                self.session.exit(self.proc.returncode)
        finally:
            up.cancel()
            await asyncio.gather(up, return_exceptions=True)
            if self.proc.returncode is None:
                self.proc.kill()
                await self.proc.wait()


class Remote:
    def __init__(self, folder, ports):
        self.folder = folder
        self.commands = {
            f"""python3 -I -B -u -c 'import base64;exec(base64.b64decode("{BLOB}"))' {port}""": port
            for port in ports
        }
        self.links = {port: [] for port in ports}
        self.tasks = []
        self.unexpected = []
        self.connections = 0
        self.fail_next = None     # (stderr bytes, exit status) for exactly one helper start
        self.failed = 0

    def connected(self, conn):
        self.connections += 1

    def forward(self, conn, host, port):
        self.unexpected.append(("forward", host, port))
        return False

    async def dispatch(self, session):
        port = self.commands.get(session.command)
        if port is None:
            self.unexpected.append(("command", str(session.command)[:60]))
            session.exit(1)
            return
        if self.fail_next:
            text, status = self.fail_next
            self.fail_next = None
            self.failed += 1
            session.stderr.write(text)
            session.exit(status)
            return
        link = Link(session, port, self.folder)
        self.links[port].append(link)
        task = asyncio.create_task(link.run())
        self.tasks.append(task)
        await asyncio.shield(task)

    async def shutdown(self):
        for links in self.links.values():
            for link in links:
                if link.proc and link.proc.returncode is None:
                    if link.frozen is not None and link.frozen.is_running():
                        link.frozen.resume()
                    link.proc.kill()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


# ----------------------------------------------------------------- local side
async def behave(name, reader, writer, state):
    if name == "echo.test":
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        writer.write(TAIL)        # produced after the request FIN
        await writer.drain()
    elif name == "gen.test":      # request, FIN, then a large response
        seed, length = struct.unpack("!IQ", await reader.read())
        rng = random.Random(seed)
        while length:
            chunk = rng.randbytes(min(length, 65536))
            writer.write(chunk)
            await writer.drain()
            length -= len(chunk)
    elif name in state["bulk"]:   # distinct, reproducible byte stream for every socket
        rng = random.Random(state["bulk"][name])
        await state["go"].wait()
        while True:
            chunk = rng.randbytes(65536)
            writer.write(chunk)
            await writer.drain()
            state["blasted"] += len(chunk)
    elif name == "hold.test":
        await reader.read()


def local_proxy(protocol, state, flavour="ok"):
    async def serve(reader, writer):
        state["accepted"] += 1
        try:
            if protocol == "http":
                head = await reader.readuntil(b"\r\n\r\n")
                if not head.startswith(b"CONNECT "):
                    return
                name = head.split(b" ", 2)[1].decode().rsplit(":", 1)[0]
                if flavour == "auth" and AUTH not in head.split(b"\r\n"):
                    writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                                 b"Proxy-Authenticate: Basic realm=\"x\"\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                    return
                if flavour == "slow":
                    await asyncio.sleep(1.5)
                if name == HOST:
                    await loop.verify_http_probe(reader, writer, head, state.get("app"))
                    state["probes"] += 1
                    return
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                greeting = await reader.readexactly(3)
                if flavour == "auth" and greeting != b"\x05\x01\x02":
                    writer.write(b"\x05\xff")
                    await writer.drain()
                    return
                if flavour == "auth":
                    writer.write(b"\x05\x02")
                    await writer.drain()
                    if await reader.readexactly(len(SOCKS_AUTH)) != SOCKS_AUTH:
                        return
                    writer.write(b"\x01\x00")
                elif greeting == b"\x05\x01\x00":
                    writer.write(b"\x05\x00")
                else:
                    return
                await writer.drain()
                try:
                    head = await reader.readexactly(5)
                except asyncio.IncompleteReadError:
                    state["probes"] += 1
                    return
                name = (await reader.readexactly(head[4] + 2))[:-2].decode()
                writer.write(b"\x05\x00\x00\x01" + bytes(6))
                await writer.drain()
            await behave(name, reader, writer, state)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()

    return serve


async def open_through(protocol, port, name, *, auth=False):
    reader, writer = await asyncio.open_connection(HOST, port)
    try:
        if protocol == "http":
            header = AUTH + b"\r\n" if auth else b""
            writer.write(f"CONNECT {name}:1 HTTP/1.1\r\n".encode() + header + b"\r\n")
            head = await reader.readuntil(b"\r\n\r\n")
            require(head.startswith(b"HTTP/1.1 200"), f"CONNECT refused: {head[:40]!r}")
        else:
            if auth:
                writer.write(b"\x05\x01\x02")
                require(await reader.readexactly(2) == b"\x05\x02", "SOCKS auth method failed")
                writer.write(SOCKS_AUTH)
                require(await reader.readexactly(2) == b"\x01\x00", "SOCKS auth failed")
            else:
                writer.write(b"\x05\x01\x00")
                require(await reader.readexactly(2) == b"\x05\x00", "SOCKS greeting failed")
            raw = name.encode()
            writer.write(b"\x05\x01\x00\x03" + bytes([len(raw)]) + raw + b"\x00\x01")
            require((await reader.readexactly(10))[:2] == b"\x05\x00", "SOCKS CONNECT failed")
    except BaseException:
        writer.close()
        raise
    return reader, writer


async def echo_round(protocol, port, size, stats, *, auth=False):
    reader, writer = await open_through(protocol, port, "echo.test", auth=auth)
    try:
        sent, got = hashlib.sha256(), hashlib.sha256()
        count = 0

        async def send():
            left = size
            while left:
                chunk = os.urandom(min(left, random.choice((1, 7, 100, 4096, 16384, 16385, 65536, 200000))))
                sent.update(chunk)
                writer.write(chunk)
                await writer.drain()
                left -= len(chunk)
            writer.write_eof()
            sent.update(TAIL)

        async def receive():
            nonlocal count
            while data := await reader.read(65536):
                got.update(data)
                count += len(data)

        await asyncio.gather(send(), receive())
        require(count == size + len(TAIL) and sent.digest() == got.digest(),
                f"{protocol} echo mismatch: sent {size}, received {count}")
        stats["rounds"] += 1
        stats["bytes"] += 2 * size
    finally:
        writer.close()


async def gen_round(protocol, port, length, stats):
    reader, writer = await open_through(protocol, port, "gen.test")
    try:
        seed = random.getrandbits(32)
        writer.write(struct.pack("!IQ", seed, length))
        writer.write_eof()
        got = hashlib.sha256()
        count = 0
        while data := await reader.read(65536):
            got.update(data)
            count += len(data)
        want = hashlib.sha256()
        rng = random.Random(seed)
        left = length
        while left:
            chunk = rng.randbytes(min(left, 65536))
            want.update(chunk)
            left -= len(chunk)
        require(count == length and want.digest() == got.digest(),
                f"{protocol} response-after-FIN mismatch: wanted {length}, received {count}")
        stats["rounds"] += 1
        stats["bytes"] += length
    finally:
        writer.close()


# -------------------------------------------------------------------- fixture
class Bench:
    def __init__(self, exe, identifier, folder, specs, interval):
        self.exe, self.identifier, self.folder = exe, identifier, folder
        self.specs = specs          # name -> (protocol, flavour)
        self.interval = interval
        self.states = {name: dict(accepted=0, probes=0, blasted=0, bulk={}, go=asyncio.Event())
                       for name in specs}
        self.ports = {}
        self.proxy_ports = {}
        self.servers = {}
        self.app = None

    def check_resume(self):
        ids = loop.read_live_json(self.config / "resume.json")
        require(sorted(ids) == sorted(self.specs), f"Lost restart intent: {ids!r}")

    def stamp(self, name):
        profiles = loop.read_live_json(self.config / "profiles.json")
        return next((p.get("lastConnectedAt") or 0) for p in profiles if p["id"] == name)

    async def ready(self, name, previous=0, timeout=40):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            require(self.app.poll() is None, "The test app exited early")
            require(not self.remote.unexpected, f"Unexpected SSH request: {self.remote.unexpected}")
            stamp = self.stamp(name)
            if stamp > previous:
                return stamp
            await asyncio.sleep(.05)
        raise TimeoutError(f"{name} did not become ready")

    def link(self, name):
        return self.remote.links[self.ports[name]][-1]

    def dump_log(self, limit=40):
        path = self.config / "logs" / "current.jsonl"
        if not path.is_file():
            log("(no app log file)")
            return
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-limit:]:
            try:
                entry = json.loads(line)
                print("   LOG", {k: entry[k] for k in entry if k not in ("id", "source")}, flush=True)
            except ValueError:
                print("   LOG", line[:240], flush=True)

    async def run(self, scenario):
        host_key, public = loop.prepare_keys(self.folder)
        self.config = fresh_config(self.exe, self.identifier, self.folder)
        for name in self.specs:
            with loop.listen(0) as sock:
                self.ports[name] = sock.getsockname()[1]
        self.remote = Remote(self.folder, self.ports.values())
        try:
            for name, (protocol, flavour) in self.specs.items():
                server = await asyncio.start_server(local_proxy(protocol, self.states[name], flavour), HOST, 0)
                self.servers[name] = server
                self.proxy_ports[name] = server.sockets[0].getsockname()[1]
            async with await loop.ssh_service(host_key, public, self.remote.forward, self.remote.connected,
                                              process_factory=self.remote.dispatch) as ssh:
                profiles = []
                for name, (protocol, flavour) in self.specs.items():
                    profile = dict(id=name, name=name, authMethod="key", tunnelMode="autoRelease",
                                   sshHost=HOST, sshPort=ssh.get_port(), sshUser=loop.USER, privateKeyPath="client",
                                   localProxyHost=HOST, localProxyPort=self.proxy_ports[name], localProxyProtocol=protocol,
                                   remoteBindHost=HOST, remoteProxyPort=self.ports[name], connectTimeoutSeconds=5,
                                   reconnectEnabled=True, reconnectIntervalSeconds=self.interval)
                    if protocol == "http" and flavour == "auth":
                        profile = loop.authorize_http(profile)
                    profiles.append(profile)
                (self.config / "profiles.json").write_text(json.dumps(profiles), encoding="utf-8")
                (self.config / "resume.json").write_text(json.dumps(list(self.specs)), encoding="utf-8")
                (self.config / "known_hosts").write_bytes(b"".join(
                    f"sshnet-{name} ".encode() + host_key.export_public_key() for name in self.specs))
                with loop.isolated_child([str(self.exe), "--sshnet-startup"], self.folder) as app:
                    self.app = app
                    for state in self.states.values():
                        state["app"] = app
                    try:
                        await scenario(self)
                        for name, (protocol, flavour) in self.specs.items():
                            if protocol == "http" and flavour != "auth":
                                require(self.states[name]["probes"] > 0, f"{name} skipped loopback verification")
                        require(not self.remote.unexpected, f"Unexpected SSH request: {self.remote.unexpected}")
                        self.check_resume()
                    finally:
                        if sys.exception():
                            self.dump_log()
        finally:
            await self.remote.shutdown()
            for server in self.servers.values():
                server.close()


# ------------------------------------------------------------------ scenarios
async def soak(bench):
    ports = bench.ports
    for name in ports:
        await bench.ready(name)
    first = {name: bench.link(name) for name in ports}
    log(f"both auto-release tunnels ready; soak starts (reconnect interval {bench.interval}s)")
    stats = dict(rounds=0, bytes=0)
    begin = monotonic()
    deadline = begin + 85

    async def worker(index):
        protocol = "http" if index % 2 == 0 else "socks5"
        while monotonic() < deadline:
            if index % 4 == 3:
                await gen_round(protocol, ports[protocol], random.randint(1, 12 << 20), stats)
            else:
                await echo_round(protocol, ports[protocol], random.choice((0, 1, 16384, 16385)) if random.random() < .15
                                 else random.randint(1, 6 << 20), stats)

    await asyncio.gather(*(worker(i) for i in range(8)))
    took = monotonic() - begin
    require(took >= 85 and stats["rounds"] >= 8 and stats["bytes"] > 0, "Incomplete soak")
    log(f"soak: {stats['rounds']} verified transfers, {stats['bytes'] / 2**20:.0f} MiB payload in {took:.1f}s "
        f"({stats['bytes'] / 2**20 / took:.1f} MiB/s) with SHA-256 match on every stream")
    for name in ports:
        links = bench.remote.links[ports[name]]
        require(links == [first[name]] and first[name].proc.returncode is None,
                f"{name} tunnel was restarted during the soak ({len(links)} helper runs)")
        log(f"  {name}: one helper for the whole run, client->helper {first[name].up / 2**20:.0f} MiB, "
            f"helper->client {first[name].down / 2**20:.0f} MiB")

    # 64-stream ceiling and slot recycling through the real client.
    port = ports["http"]
    held = [await open_through("http", port, "hold.test") for _ in range(64)]
    reader, writer = await asyncio.open_connection(HOST, port)
    writer.write(b"CONNECT hold.test:1 HTTP/1.1\r\n\r\n")
    try:
        extra = await asyncio.wait_for(reader.read(64), 6)
        outcome = f"closed with {extra!r}"
    except ConnectionError as error:
        extra = b""
        outcome = f"reset ({type(error).__name__})"
    except TimeoutError:
        extra = b"?"
        outcome = "left hanging for 6s"
    writer.close()
    require(extra == b"", f"65th stream was not refused: {outcome}")
    log(f"64 concurrent streams established; the 65th was {outcome}")
    held.pop()[1].close()
    begin = monotonic()
    while True:
        try:
            pair = await open_through("http", port, "hold.test")
            break
        except (RuntimeError, ConnectionError, asyncio.IncompleteReadError):
            require(monotonic() - begin < 5, "A released slot was not reusable within 5s")
            await asyncio.sleep(.05)
    log(f"slot reusable {monotonic() - begin:.2f}s after one stream closed")
    held.append(pair)
    for _, w in held:
        w.close()
    await asyncio.sleep(1)
    fresh = [await open_through("http", port, "echo.test") for _ in range(64)]
    for index, (r, w) in enumerate(fresh):
        token = os.urandom(1000)
        w.write(token)
        await w.drain()
        require(await asyncio.wait_for(r.readexactly(1000), 5) == token, f"recycled stream {index} corrupted data")
    for _, w in fresh:
        w.close()
    log("all 64 slots recycled: 64 new streams opened and each echoed 1000 bytes correctly")
    await asyncio.sleep(1)

    # Local proxy goes away while the tunnel stays connected.
    stamp = bench.stamp("http")
    bench.servers["http"].close()
    await asyncio.sleep(.3)
    begin = monotonic()
    reader, writer = await asyncio.open_connection(HOST, port)
    writer.write(b"CONNECT echo.test:1 HTTP/1.1\r\n\r\n")
    try:
        data = await asyncio.wait_for(reader.read(64), 20)
        require(not data, f"Forwarded to another proxy after configured proxy stopped: {data!r}")
        outcome = f"closed with {data!r}"
    except ConnectionError as error:
        outcome = f"reset ({type(error).__name__})"
    writer.close()
    log(f"local proxy stopped: a new stream was {outcome} after {monotonic() - begin:.2f}s")
    await asyncio.sleep(8)
    require(bench.remote.links[port] == [first["http"]] and first["http"].proc.returncode is None,
            "The tunnel dropped when only the local proxy was down")
    require(bench.stamp("http") == stamp, "The proxy outage changed the tunnel timestamp")
    before = bench.states["http"]["probes"]
    bench.servers["http"] = await asyncio.start_server(
        local_proxy("http", bench.states["http"]), HOST, bench.proxy_ports["http"])
    await echo_round("http", port, 1 << 20, stats)
    require(bench.states["http"]["probes"] > before, "Replacement proxy was not verified again")
    require(bench.remote.links[port] == [first["http"]], "Tunnel restarted after proxy restart")
    log("local proxy restarted on the same port: 1 MiB echo verified on the same tunnel, no reconnect needed")
    log("RESULT soak: PASS")


async def timed_connect(port, index):
    begin = monotonic()
    reader, writer = await asyncio.wait_for(open_through("http", port, "echo.test"), 25)
    handshake = monotonic() - begin
    try:
        require(handshake <= 25, f"CONNECT {index} exceeded 25s: {handshake:.2f}s")
        token = os.urandom(1024)
        writer.write(token)
        await writer.drain()
        reply = await asyncio.wait_for(reader.readexactly(len(token)), 25)
        require(reply == token, f"CONNECT {index} corrupted the echo payload")
        log(f"CONNECT {index}: handshake {handshake:.2f}s, "
            f"verified 1 KiB echo in {monotonic() - begin - handshake:.2f}s")
    finally:
        writer.close()


async def starve(bench, streams, rate, watch, *, latency=False):
    """Keep every bulk stream alive for the full measured interval under one limiter."""
    port = bench.ports["http"]
    stamp = await bench.ready("http")
    link = bench.link("http")
    state = bench.states["http"]
    link.up_rate = rate
    counts = [0] * streams
    first = [0.] * streams
    last = [0.] * streams

    async def drain(index, reader, writer):
        rng = random.Random(index)
        pending = bytearray()
        try:
            while data := await reader.read(65536):
                while len(pending) < len(data):
                    pending.extend(rng.randbytes(65536))
                require(pending[:len(data)] == data, f"Stream {index} corrupt at {counts[index]}")
                del pending[:len(data)]
                counts[index] += len(data)
                last[index] = monotonic()
                first[index] = first[index] or last[index]
            raise RuntimeError(f"Stream {index} closed during the rate limit")
        finally:
            writer.close()

    tasks = []
    try:
        for index in range(streams):
            name = f"blast{index}.test"
            state["bulk"][name] = index
            pair = await open_through("http", port, name)
            tasks.append(asyncio.create_task(drain(index, *pair)))
        begin = monotonic()
        base = link.up
        state["go"].set()
        log(f"limiting client -> helper to {rate} B/s across {streams} streams for >= {watch}s")
        report = 15
        while True:
            await asyncio.sleep(.25)
            now = monotonic()
            elapsed = now - begin
            for task in tasks:
                if task.done():
                    task.result()
            require(bench.app.poll() is None and link.proc.returncode is None and not link.conn.is_closed(),
                    f"Tunnel died during a working transfer at {elapsed:.1f}s")
            require(bench.remote.links[port] == [link] and bench.stamp("http") == stamp,
                    "Tunneled streams were interrupted by a reconnect")
            require(all(now - (t or begin) < 30 for t in last), f"A stream stalled: {counts}")
            if elapsed >= report:
                log(f"  {elapsed:.1f}s: cumulative verified KiB per socket {[n // 1024 for n in counts]}")
                report += 15
            # One shared interval bracketed by verified bytes on *all* streams.
            if all(first) and min(last) - max(first) >= watch:
                break
        delivered = link.up - base
        require(.75 * rate * elapsed <= sum(counts) <= delivered <= 1.06 * rate * elapsed + 65536,
                f"Not a sustained rate-limited transfer: {sum(counts)} bytes, wire={delivered}")
        require(min(counts) >= .25 * rate * watch / streams, f"Stream starved: {counts}")
        log(f"Bulk load: {min(last) - max(first):.2f}s of simultaneous verified transfer, "
            f"{sum(counts) / elapsed / 1024:.1f} KiB/s total, bytes per stream {counts}")
        if latency:
            before = counts.copy()
            await asyncio.gather(timed_connect(port, 1), timed_connect(port, 2))
            # Check that short requests neither closed nor displaced the original uploads.
            async with asyncio.timeout(15):
                while any(now == old for now, old in zip(counts, before)):
                    await asyncio.sleep(.1)
            for task in tasks:
                if task.done():
                    task.result()
            require(bench.remote.links[port] == [link] and bench.stamp("http") == stamp
                    and link.proc.returncode is None and not link.conn.is_closed(),
                    "Tunnel restarted while serving new CONNECT requests")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def outage(bench, mode):
    ports = bench.ports
    stamps = {name: await bench.ready(name) for name in ports}
    victim, bystander = bench.link("http"), bench.link("socks5")
    stats = dict(rounds=0, bytes=0)
    await echo_round("http", ports["http"], 1 << 18, stats)
    reader, writer = await open_through("socks5", ports["socks5"], "echo.test")
    # Let at least one more heartbeat cycle complete so the fault lands mid-lease.
    await asyncio.sleep(13)
    fault = monotonic()
    if mode == "up":
        victim.drop_up = True
        log("FAULT: client->helper bytes are discarded; SSH transport and helper->client stay healthy")
    else:
        require(victim.proc.returncode is None, "Fixture helper exited before freeze")
        victim.frozen = psutil.Process(victim.proc.pid)
        victim.frozen.suspend()
        log("FAULT: helper process frozen (no pings, no exit, listener still bound); SSH transport healthy")
    seen = dict(exit=None, gone=None, ready=None, usable=None, resumed=None)
    attempts = 1
    while monotonic() - fault < 240:
        now = monotonic() - fault
        token = os.urandom(64)
        writer.write(token)
        await writer.drain()
        require(await asyncio.wait_for(reader.readexactly(64), 5) == token, "Bystander stream was disrupted")
        if seen["exit"] is None and victim.proc.returncode is not None:
            seen["exit"] = now
            log(f"  +{now:6.2f}s helper exited with code {victim.proc.returncode} (remote port released)")
        if seen["gone"] is None and victim.conn.is_closed():
            seen["gone"] = now
            log(f"  +{now:6.2f}s client closed the faulty SSH connection")
        links = bench.remote.links[ports["http"]]
        while attempts < len(links):
            attempts += 1
            log(f"  +{now:6.2f}s client opened SSH session #{attempts} for the same port")
        if mode == "freeze" and seen["resumed"] is None and now >= 100:
            victim.frozen.resume()
            victim.frozen = None
            seen["resumed"] = now
            log(f"  +{now:6.2f}s helper process resumed")
        if seen["ready"] is None and bench.stamp("http") > stamps["http"]:
            seen["ready"] = now
            log(f"  +{now:6.2f}s app reports the tunnel connected again")
            await echo_round("http", ports["http"], 1 << 18, stats)
            seen["usable"] = monotonic() - fault
            log(f"  +{seen['usable']:6.2f}s proxy usable again through the original port (256 KiB echo verified)")
            break
        await asyncio.sleep(.25)
    require(seen["usable"] is not None, "The tunnel did not recover within 240s")
    require(victim.proc.returncode is not None and victim.conn.is_closed(), "Old session leaked")
    require(bench.stamp("socks5") == stamps["socks5"], "Unrelated tunnel restarted")
    require(bench.remote.links[ports["socks5"]] == [bystander] and bystander.proc.returncode is None,
            "The unaffected tunnel was restarted")
    busy = [l for l in bench.remote.links[ports["http"]][1:-1]]
    log(f"RESULT outage/{mode}: port released +{seen['exit']}, client gave up +{seen['gone']}, "
        f"reconnected +{seen['ready']}, usable +{seen['usable']}; "
        f"{len(busy)} intermediate attempt(s) met a busy port; bystander tunnel and its open stream unaffected")
    writer.close()


async def appkill(bench):
    """Kill only the desktop process (not its job) and watch what the remote side sees."""
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    stats = dict(rounds=0, bytes=0)
    await echo_round("http", port, 1 << 18, stats)
    app = psutil.Process(bench.app.pid)
    children = [child for child in app.children() if child.name().lower() == "ssh.exe"]
    require(len(children) == 1, "Expected one ssh.exe child of the isolated smoke build")
    log(f"app pid {app.pid} has children: {[(c.name(), c.pid) for c in children]}")
    begin = monotonic()
    bench.app.kill()                # Use our own Popen handle, not a process name.
    log("FAULT: desktop process force-killed (children left to the product's own cleanup)")
    while link.proc.returncode is None and monotonic() - begin < 90:
        await asyncio.sleep(.05)
    took = monotonic() - begin
    alive = [c.pid for c in children if c.is_running() and c.status() != psutil.STATUS_ZOMBIE]
    require(not alive and link.proc.returncode is not None, f"Leaked SSH children {alive} or helper")
    log(f"RESULT appkill: helper exit code {link.proc.returncode} after {took:.2f}s; "
        f"ssh.exe children still alive: {alive}; resume.json = {(bench.config / 'resume.json').read_text()}")
    with loop.listen(port):
        log("remote port re-bindable immediately after the kill")


HICCUPS = {
    "nopython": (b"bash: line 1: python3: command not found\n", 127),
    "killed": (b"Killed\n", 137),
    "silent137": (b"", 137),
    "killed1": (b"Killed\n", 1),
    "other3": (b"some other failure\n", 3),
}


async def hiccup(bench, flavour, watch):
    """One remote command failure must not erase a previously working profile."""
    port = bench.ports["http"]
    stamp = await bench.ready("http")
    link = bench.link("http")
    stats = dict(rounds=0, bytes=0)
    await echo_round("http", port, 1 << 18, stats)
    bench.remote.fail_next = HICCUPS[flavour]
    before = bench.remote.connections
    begin = monotonic()
    link.conn.abort()
    log(f"disconnecting; next remote command will fail once: {flavour}")
    while bench.stamp("http") <= stamp:
        bench.check_resume()
        require(bench.app.poll() is None, "App exited during reconnect")
        require(monotonic() - begin < watch, "No recovery after one remote failure")
        await asyncio.sleep(.1)
    require(bench.remote.failed == 1 and bench.remote.connections >= before + 2,
            "Client failed to retry the injected command failure")
    require(bench.link("http") is not link and link.proc.returncode is not None,
            "Previous helper still owns the listener")
    await echo_round("http", port, 1 << 18, stats)
    bench.check_resume()
    log(f"PASS hiccup/{flavour}: reconnected in {monotonic() - begin:.2f}s with resume and verified echo")


async def probe(bench):
    for name, port in bench.ports.items():
        await bench.ready(name, timeout=30)
        require(len(bench.remote.links[port]) == 1, f"{name} did not start on its first SSH session")
    stats = dict(rounds=0, bytes=0)
    await echo_round("http", bench.ports["control"], 65536, stats)
    begin = monotonic()
    await echo_round("http", bench.ports["slow"], 65536, stats)
    require(monotonic() - begin >= 1.45, "The 1.5s proxy was not used")
    for name, protocol in (("auth407", "http"), ("socksauth", "socks5")):
        reader, writer = await asyncio.open_connection(HOST, bench.ports[name])
        try:
            if protocol == "http":
                writer.write(b"CONNECT echo.test:1 HTTP/1.1\r\n\r\n")
                response = await reader.readuntil(b"\r\n\r\n")
                require(response.startswith(b"HTTP/1.1 407 ") and b"Proxy-Authenticate: Basic" in response,
                        "Missing HTTP proxy challenge")
            else:
                writer.write(b"\x05\x01\x00")
                require(await reader.readexactly(2) == b"\x05\xff",
                        "SOCKS5 server should reject a client offering only no-auth")
        finally:
            writer.close()
        # A challenge is not proof of usability. Offer the fixture credentials on
        # a new connection and verify the post-authentication response byte-for-byte.
        await echo_round(protocol, bench.ports[name], 65536, stats, auth=True)
    require(stats["rounds"] == 4 and bench.remote.connections == 4, "Unexpected probe reconnect")
    log("PASS probe: plain HTTP, slow HTTP, HTTP 407 and SOCKS5 05ff plus authenticated echoes")


SCENARIOS = {
    "soak": (dict(http=("http", "ok"), socks5=("socks5", "ok")), 10),
    "starve": (dict(http=("http", "ok")), 10),
    "latency": (dict(http=("http", "ok")), 10),
    "up": (dict(http=("http", "ok"), socks5=("socks5", "ok")), 10),
    "freeze": (dict(http=("http", "ok"), socks5=("socks5", "ok")), 10),
    "appkill": (dict(http=("http", "ok")), 10),
    "hiccup": (dict(http=("http", "ok")), 3),
    "probe": (dict(control=("http", "ok"), auth407=("http", "auth"), slow=("http", "slow"),
                   socksauth=("socks5", "auth")), 3),
}


async def main(args):
    specs, interval = SCENARIOS[args.scenario]
    with tempfile.TemporaryDirectory(prefix="sshnet_verify_") as temp:
        bench = Bench(args.exe.resolve(strict=True), args.identifier, Path(temp), specs, interval)
        if args.scenario == "soak":
            scenario = soak
        elif args.scenario == "starve":
            scenario = lambda b: starve(b, args.streams, args.rate, args.watch)  # noqa: E731
        elif args.scenario == "latency":
            scenario = lambda b: starve(b, args.streams, args.rate, 15, latency=True)  # noqa: E731
        elif args.scenario == "probe":
            scenario = probe
        elif args.scenario == "appkill":
            scenario = appkill
        elif args.scenario == "hiccup":
            scenario = lambda b: hiccup(b, args.flavour, args.watch)  # noqa: E731
        else:
            scenario = lambda b: outage(b, args.scenario)  # noqa: E731
        async with asyncio.timeout(420):
            await bench.run(scenario)


if __name__ == "__main__":
    if sys.platform != "win32":
        sys.exit("Windows with the isolated smoke build is required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=sorted(SCENARIOS))
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--identifier", required=True)
    parser.add_argument("--streams", type=int, default=8)
    parser.add_argument("--rate", type=int, default=32768)
    parser.add_argument("--watch", type=int, default=120)
    parser.add_argument("--flavour", default="nopython", choices=sorted(HICCUPS))
    arguments = parser.parse_args()
    if not 1 <= arguments.streams <= 64 or arguments.rate <= 0 or arguments.watch <= 0:
        parser.error("Expected 1..64 streams, a positive byte rate and a positive watch interval")
    if arguments.scenario == "starve" and arguments.watch < 120:
        parser.error("The starve regression requires at least 120 seconds")
    print(sys.version.split()[0], arguments.scenario, flush=True)
    asyncio.run(main(arguments))
    log(f"PASS {arguments.scenario}")
