"""Recovery and capacity checks. Run only with a disposable Windows app built with --build-only.

Drives the disposable smoke build (unique identifier, private temp profile dir,
temp keys, loopback only) against a local AsyncSSH fixture. It reuses the project's
tests/regression/verify_app.py helpers by import and never touches the installed app,
the real network, real profiles or real credentials. All profiles use key auth.
"""

import argparse
import asyncio
from collections import deque
from contextlib import suppress
import json
import os
import random
import socket
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from time import monotonic

import asyncssh
import psutil

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "regression"))
sys.path.insert(0, str(ROOT / "tests"))
import verify_app as va          # noqa: E402
import ssh_loopback as loop      # noqa: E402

HOST = loop.HOST
HEADER = struct.Struct("!cII")
log = va.log
FAILS = []


def verdict(ok, text):
    if not ok:
        FAILS.append(text)
    log(("PASS " if ok else "FAIL ") + text)


class Scan:
    """Follow frame boundaries in a byte stream without keeping payloads."""

    def __init__(self, callback):
        self.head = bytearray()
        self.skip = 0
        self.callback = callback
        self.broken = False

    def feed(self, data, now):
        if self.broken:
            return
        i, n = 0, len(data)
        while i < n:
            if self.skip:
                step = min(self.skip, n - i)
                self.skip -= step
                i += step
                continue
            take = data[i:i + 9 - len(self.head)]
            self.head += take
            i += len(take)
            if len(self.head) == 9:
                kind, sid, size = HEADER.unpack(self.head)
                self.head.clear()
                if size > 16384:
                    self.broken = True
                    return
                self.skip = size
                self.callback(kind, sid, size, now)


class Link:
    """One SSH exec session running the real helper behind a controllable link.

    Each direction has an elastic buffer (as sshd and TCP have), then an optional
    one-way delay and an optional byte-rate limit. 'up' is client -> helper.
    """

    CAP = 4 << 20

    def __init__(self, session, port, folder, prefix=b""):
        self.session = session
        self.conn = session.get_extra_info("connection")
        self.port = port
        self.folder = folder
        self.prefix = prefix
        self.proc = None
        self.rate = dict(up=None, down=None)
        self.delay = dict(up=0.0, down=0.0)
        self.drop = dict(up=False, down=False)
        self.count = dict(up=0, down=0)
        self.started = monotonic()
        self.exited = None
        self.client_gone = None
        self.frozen = None
        self.beats = []            # one dict per challenge
        self.frames = dict(up={}, down={})
        self.events = []          # O, F, X only, by source direction and stream id
        self.closed = set()
        self.changed = asyncio.Event()
        self.scan = dict(
            down_src=Scan(lambda k, s, n, t: self.seen("down", k, t, "p", sid=s)),
            down_dst=Scan(lambda k, s, n, t: self.seen("down", k, t, "pd", tally=False)),
            up_src=Scan(lambda k, s, n, t: self.seen("up", k, t, "a", sid=s)),
            up_dst=Scan(lambda k, s, n, t: self.seen("up", k, t, "ad", tally=False)),
        )

    # compatibility with verify_app's field names
    @property
    def up(self):
        return self.count["up"]

    @property
    def down(self):
        return self.count["down"]

    def seen(self, direction, kind, now, mark, tally=True, sid=None):
        if tally:
            if kind in (b"O", b"F", b"X"):
                self.events.append((direction, kind, sid))
                if direction == "down" and kind in (b"F", b"X"):
                    self.closed.add(sid)
                    self.changed.set()
            table = self.frames[direction]
            table[kind] = table.get(kind, 0) + 1
        if direction == "down" and kind == b"P":
            if mark == "p":
                self.beats.append(dict(p=now))
            elif self.beats:
                self.beats[-1].setdefault(mark, now)
        elif direction == "up" and kind == b"A" and self.beats:
            self.beats[-1].setdefault(mark, now)

    def ids(self, direction, kind, offset=0):
        return [sid for d, k, sid in self.events[offset:] if d == direction and k == kind]

    async def closed_by_helper(self, streams):
        async with asyncio.timeout(8):
            while not set(streams).issubset(self.closed):
                self.changed.clear()
                await self.changed.wait()

    def heartbeat_delays(self):
        """Seconds from the helper emitting a challenge to its reply reaching the helper."""
        return [round(b["ad"] - b["p"], 2) for b in self.beats if "ad" in b]

    async def pipe(self, direction, read, write, src, dst, on_end=None):
        queue = asyncio.Queue()
        held = 0
        space = asyncio.Event()
        space.set()

        async def intake():
            nonlocal held
            try:
                while True:
                    data = await read()
                    if not data:
                        break
                    now = monotonic()
                    src.feed(data, now)
                    if self.drop[direction]:
                        continue
                    held += len(data)
                    queue.put_nowait((now, data))
                    if held > self.CAP:
                        space.clear()
                        await space.wait()
            except (ConnectionError, asyncssh.Error, OSError):
                pass
            finally:
                queue.put_nowait(None)

        async def deliver():
            nonlocal held
            budget = monotonic()
            while True:
                item = await queue.get()
                if item is None:
                    break
                at, data = item
                step = 4096 if self.rate[direction] else len(data)
                for offset in range(0, len(data), step):
                    part = data[offset:offset + step]
                    wait = at + self.delay[direction] - monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                    rate = self.rate[direction]
                    if rate:
                        budget = max(budget, monotonic() - .25) + len(part) / rate
                        wait = budget - monotonic()
                        if wait > 0:
                            await asyncio.sleep(wait)
                    if self.drop[direction]:
                        continue
                    try:
                        await write(part)
                    except (ConnectionError, asyncssh.Error, OSError):
                        continue
                    dst.feed(part, monotonic())
                    self.count[direction] += len(part)
                held -= len(data)
                if held <= self.CAP:
                    space.set()

        feeder = asyncio.create_task(intake())
        try:
            await deliver()
        finally:
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
            if on_end:
                on_end()

    async def run(self):
        pipe = asyncio.subprocess.PIPE
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", "-u", "-c", va.CODE, str(self.port), *self.helper_flags,
            stdin=pipe, stdout=pipe, stderr=pipe, cwd=self.folder,
            env=loop.isolated_env(self.folder), creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if self.prefix:
            self.session.stdout.write(self.prefix)

        async def to_helper(part):
            self.proc.stdin.write(part)
            await self.proc.stdin.drain()

        async def to_client(part):
            if not self.conn.is_closed():
                self.session.stdout.write(part)
                await self.session.stdout.drain()

        def client_left():
            self.client_gone = monotonic()
            with suppress(Exception):
                self.proc.stdin.close()      # what sshd does when the client goes away

        async def errors():
            while data := await self.proc.stderr.read(65536):
                if not self.conn.is_closed():
                    with suppress(ConnectionError, asyncssh.Error, OSError):
                        self.session.stderr.write(data)

        up = asyncio.create_task(self.pipe(
            "up", lambda: self.session.stdin.read(65536), to_helper,
            self.scan["up_src"], self.scan["up_dst"], client_left))
        try:
            await asyncio.gather(
                self.pipe("down", lambda: self.proc.stdout.read(65536), to_client,
                          self.scan["down_src"], self.scan["down_dst"]),
                errors(), self.proc.wait())
            self.exited = monotonic()
            if not self.conn.is_closed():
                self.session.exit(self.proc.returncode)
        finally:
            up.cancel()
            await asyncio.gather(up, return_exceptions=True)
            if self.proc.returncode is None:
                self.proc.kill()             # our own fixture helper
                await self.proc.wait()


class Remote:
    def __init__(self, folder, ports):
        self.folder = folder
        self.commands = {
            f"""python3 -I -B -u -c 'import base64;exec(base64.b64decode("{va.BLOB}"))' {port}""": port
            for port in ports
        }
        self.default_commands = dict(self.commands)
        self.flags = {}
        self.links = {port: [] for port in ports}
        self.script = {port: deque() for port in ports}
        self.starts = {port: [] for port in ports}
        self.tasks = []
        self.unexpected = []
        self.connections = 0
        self.connect_times = []
        self.failed = 0
        self.reject_auth = False
        self.auth_attempts = 0
        self.silent_seconds = []

    def connected(self, conn):
        self.connections += 1
        self.connect_times.append(monotonic())

    def forward(self, conn, host, port):
        self.unexpected.append(("forward", host, port))
        return False

    async def dispatch(self, session):
        port = self.commands.get(session.command)
        if port is None:
            self.unexpected.append(("command", str(session.command)[:60]))
            session.exit(1)
            return
        self.starts[port].append(monotonic())
        prefix = b""
        if self.script[port]:
            action = self.script[port].popleft()
            self.failed += 1
            kind = action[0]
            if kind == "exit":
                session.stderr.write(action[1])
                session.exit(action[2])
                return
            if kind == "stdout":
                session.stdout.write(action[1])
                session.exit(action[2])
                return
            if kind == "frame":
                session.stdout.write(HEADER.pack(action[1], port, 0))
                session.exit(0)
                return
            if kind == "hang":
                conn = session.get_extra_info("connection")
                started = monotonic()
                try:
                    await asyncio.wait_for(conn.wait_closed(), action[1])
                finally:
                    self.silent_seconds.append(monotonic() - started)
                with suppress(Exception):
                    session.exit(1)
                return
            if kind == "prefix":
                prefix = action[1]
        link = Link(session, port, self.folder, prefix)
        link.helper_flags = self.flags.get(port, ())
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


def ssh_server(remote, host_key, public, port=0):
    class Server(asyncssh.SSHServer):
        def connection_made(self, conn):
            self.conn = conn
            remote.connected(conn)

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            remote.auth_attempts += 1
            return not remote.reject_auth and username == loop.USER and key == public

        def server_requested(self, host, port):
            return remote.forward(self.conn, host, port)

    return asyncssh.create_server(
        Server, HOST, port, config=None, server_host_keys=[host_key],
        gss_host=None, rdns_lookup=False, gss_auth=False, gss_kex=False,
        agent_forwarding=False, password_auth=False, kbdint_auth=False,
        process_factory=remote.dispatch, encoding=None,
    )


# ------------------------------------------------------------- local targets
_behave = va.behave


async def behave(name, reader, writer, state):
    if name.startswith("sink") and name[4:].split(".")[0].isdigit():                 # verify a seeded upload from the remote side
        index = int(name[4:].split(".")[0])
        rng = random.Random(5000 + index)
        pending = bytearray()
        sunk = state.setdefault("sunk", {})
        marks = state.setdefault("sunk_time", {})
        sunk.setdefault(index, 0)
        while data := await reader.read(65536):
            while len(pending) < len(data):
                pending.extend(rng.randbytes(65536))
            if pending[:len(data)] != data:
                state["corrupt"] = f"sink {index} at {sunk[index]}"
                return
            del pending[:len(data)]
            sunk[index] += len(data)
            now = monotonic()
            marks.setdefault(index, [now, now])[1] = now
    elif name == "drop.test":                   # the target hangs up first, on command
        await state.setdefault("drop", asyncio.Event()).wait()
    else:
        await _behave(name, reader, writer, state)


va.behave = behave


def odd_service(flavour, state):
    """Things that listen on the configured port but are not a usable proxy."""
    async def serve(reader, writer):
        state["accepted"] += 1
        try:
            if flavour == "banner":
                writer.write(b"SSH-2.0-OpenSSH_for_Windows_9.5\r\n")
                await writer.drain()
                await reader.read()
            elif flavour == "mute":
                await reader.read()
            elif flavour == "echoing":
                while data := await reader.read(4096):
                    writer.write(data)
                    await writer.drain()
            elif flavour == "slow4":
                await reader.readuntil(b"\r\n\r\n")
                await asyncio.sleep(4)
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            elif flavour.startswith("http"):
                head = await reader.readuntil(b"\r\n\r\n")
                if not head.startswith(b"CONNECT "):
                    return
                target = head.split(b" ", 2)[1].decode()
                name, _, port = target.rpartition(":")
                if name == HOST and port.isdigit() and 0 < int(port) <= 65535:
                    state["probes"] += 1
                    status = {"http403": b"403 Forbidden", "http502": b"502 Bad Gateway",
                              "http503": b"503 Service Unavailable", "http404": b"404 Not Found",
                              "http407": b"407 Proxy Authentication Required"}[flavour]
                    extra = b'Proxy-Authenticate: Basic realm="local"\r\n' if flavour == "http407" else b""
                    writer.write(b"HTTP/1.1 " + status + b"\r\n" + extra + b"Content-Length: 0\r\n\r\n")
                    await writer.drain()
                    return
                if name != "echo.test" or (flavour == "http407" and va.AUTH not in head.split(b"\r\n")):
                    return
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await behave(name, reader, writer, state)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()
    return serve


# -------------------------------------------------------------------- fixture
class Bench(va.Bench):
    """verify_app's helpers with an explicit lifecycle (restart, pre-start faults)."""

    def __init__(self, exe, identifier, folder, specs, interval):
        super().__init__(exe, identifier, folder, {k: v[:2] for k, v in specs.items()}, interval)
        self.full = specs
        self.child = None
        self.ssh = None
        self.log_seen = 0

    async def setup(self):
        self.host_key, self.public = loop.prepare_keys(self.folder)
        self.config = va.fresh_config(self.exe, self.identifier, self.folder)
        for name in self.full:
            with loop.listen(0) as sock:
                self.ports[name] = sock.getsockname()[1]
        va.require(len(set(self.ports.values())) == len(self.ports), "Test port collision")
        self.remote = Remote(self.folder, self.ports.values())
        for name, spec in self.full.items():
            protocol, flavour = spec[:2]
            if flavour == "closed":
                with loop.listen(0) as sock:
                    self.proxy_ports[name] = sock.getsockname()[1]
                continue
            await self.start_proxy(name, 0)
        self.ssh = await ssh_server(self.remote, self.host_key, self.public)
        self.ssh_port = self.ssh.get_port()
        self.write_profiles()
        (self.config / "resume.json").write_text(json.dumps(list(self.full)), encoding="utf-8")
        (self.config / "known_hosts").write_bytes(b"".join(
            f"sshnet-{name} ".encode() + self.host_key.export_public_key() for name in self.full))

    async def start_proxy(self, name, port, flavour=None):
        protocol, default = self.full[name][:2]
        flavour = flavour or default
        handler = (va.local_proxy(protocol, self.states[name], flavour) if flavour in ("ok", "auth", "slow")
                   else odd_service(flavour, self.states[name]))
        server = await asyncio.start_server(handler, HOST, port)
        self.servers[name] = server
        self.proxy_ports[name] = server.sockets[0].getsockname()[1]

    def write_profiles(self, **overrides):
        profiles = []
        for name, spec in self.full.items():
            if overrides.get(name) == "delete":
                continue
            profile = dict(
                id=name, name=name, authMethod="key", tunnelMode="autoRelease",
                sshHost=HOST, sshPort=self.ssh_port, sshUser=loop.USER, privateKeyPath="client",
                localProxyHost=HOST, localProxyPort=self.proxy_ports[name], localProxyProtocol=spec[0],
                remoteBindHost=HOST, remoteProxyPort=self.ports[name], connectTimeoutSeconds=5,
                reconnectEnabled=True, reconnectIntervalSeconds=self.interval)
            stamp = None
            if (self.config / "profiles.json").exists():
                stamp = self.stamp(name)
            if stamp:
                profile["lastConnectedAt"] = stamp
            if spec[0] == "http" and spec[1] in {"auth", "http403", "http502", "http503", "http407"}:
                profile = loop.authorize_http(profile)
            profile.update(overrides.get(name) or {})
            profiles.append(profile)
        # Use a fixed allowlist for the full shell command. Never parse or
        # execute an arbitrary argument received from the SSH client.
        flags = {"stable": (), "weakNetwork": ("--weak-network",), "throughput": ("--throughput",)}
        self.remote.flags = {self.ports[p["id"]]: flags[p.get("flowControl", "stable")] for p in profiles}
        self.remote.commands = {" ".join((cmd, *self.remote.flags.get(port, ()))): port
                                for cmd, port in self.remote.default_commands.items()}
        (self.config / "profiles.json").write_text(json.dumps(profiles), encoding="utf-8")

    def start_app(self):
        self.child = loop.isolated_child([str(self.exe), "--sshnet-startup"], self.folder)
        self.app = self.child.__enter__()
        for state in self.states.values():
            state["app"] = self.app

    def stop_app(self):
        if self.child is not None:
            child, self.child = self.child, None
            child.__exit__(None, None, None)     # terminates only this test's own job object

    def resume(self):
        try:
            return sorted(loop.read_live_json(self.config / "resume.json"))
        except (ValueError, OSError):
            return None

    def new_logs(self):
        path = self.config / "logs" / "current.jsonl"
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        fresh, self.log_seen = lines[self.log_seen:], len(lines)
        out = []
        for line in fresh:
            try:
                entry = json.loads(line)
                out.append((entry.get("level"), entry.get("profileId") or entry.get("profile_id"),
                            entry.get("message")))
            except ValueError:
                out.append(("?", None, line[:200]))
        return out

    def show_logs(self, limit=14, only=None):
        entries = [e for e in self.new_logs() if only is None or e[1] == only]
        for level, profile, message in entries[-limit:]:
            print(f"      APPLOG {level} [{profile}] {str(message)[:210]}", flush=True)
        return entries

    async def teardown(self):
        self.stop_app()
        if self.ssh:
            self.ssh.close()
        if hasattr(self, "remote"):
            await self.remote.shutdown()
        for server in self.servers.values():
            server.close()


async def token_echo(reader, writer, size=64, timeout=5):
    token = os.urandom(size)
    writer.write(token)
    await writer.drain()
    return await asyncio.wait_for(reader.readexactly(size), timeout) == token


# ------------------------------------------------------------------ scenarios
async def starve(bench, args):
    """Sustained transfer under a byte-rate limit in one or both directions."""
    streams, rate, direction, watch = args.streams, args.rate, args.dir, args.watch
    # The Windows plan runs this setup in place of verify_app.py starve. Keep that script's tighter limits here.
    strict = (direction, streams, rate) == ("up", 8, 32768) and watch >= 120
    stall_limit = 30 if strict else 45
    longest = 0.
    port = bench.ports["http"]
    stamp = await bench.ready("http")
    link = bench.link("http")
    state = bench.states["http"]
    downloads = streams if direction == "up" else 0 if direction == "down" else streams // 2
    uploads = streams - downloads
    counts = [0] * streams
    first = [0.] * streams
    last = [0.] * streams
    problems = []
    tasks = []

    async def download(index, reader, writer):          # local target -> remote client ("up" link)
        rng = random.Random(index)
        pending = bytearray()
        try:
            while data := await reader.read(65536):
                while len(pending) < len(data):
                    pending.extend(rng.randbytes(65536))
                if pending[:len(data)] != data:
                    problems.append(f"download {index} corrupt at {counts[index]}")
                    return
                del pending[:len(data)]
                counts[index] += len(data)
                last[index] = monotonic()
                first[index] = first[index] or last[index]
            problems.append(f"download {index} closed at {monotonic() - begin:.1f}s")
        finally:
            writer.close()

    async def upload(index, reader, writer):            # remote client -> local sink ("down" link)
        rng = random.Random(5000 + index)
        try:
            while True:
                writer.write(rng.randbytes(65536))
                await writer.drain()
        except (ConnectionError, OSError):
            problems.append(f"upload {index} closed at {monotonic() - begin:.1f}s")
        finally:
            writer.close()

    begin = monotonic()
    for index in range(downloads):
        name = f"blast{index}.test"
        state["bulk"][name] = index
        pair = await va.open_through("http", port, name)
        tasks.append(asyncio.create_task(download(index, *pair)))
    upload_pairs = [await va.open_through("http", port, f"sink{index}.test") for index in range(downloads, streams)]
    if direction in ("up", "both"):
        link.rate["up"] = rate
    if direction in ("down", "both"):
        link.rate["down"] = rate
    begin = monotonic()
    base = dict(link.count)
    state["go"].set()
    for index, pair in zip(range(downloads, streams), upload_pairs):
        tasks.append(asyncio.create_task(upload(index, *pair)))
    log(f"limit {rate} B/s on '{direction}', {downloads} download + {uploads} upload streams, watch >= {watch}s")
    probes = []

    async def new_connect(tag):
        start = monotonic()
        try:
            reader, writer = await asyncio.wait_for(va.open_through("http", port, "echo.test"), 120)
        except Exception as error:      # noqa: BLE001
            probes.append((tag, None, None, repr(error)[:80]))
            return
        handshake = monotonic() - start
        try:
            ok = await token_echo(reader, writer, 1024, 120)
            probes.append((tag, round(handshake, 2), round(monotonic() - start - handshake, 2), "ok" if ok else "MISMATCH"))
        except Exception as error:      # noqa: BLE001
            probes.append((tag, round(handshake, 2), None, repr(error)[:80]))
        finally:
            writer.close()

    probe_tasks = []
    probe_at = [watch * .3, watch * .3, watch * .6]
    report = 20
    outcome = None
    while True:
        await asyncio.sleep(.25)
        now = monotonic()
        elapsed = now - begin
        sunk = state.get("sunk", {})
        marks = state.get("sunk_time", {})
        for index in range(downloads, streams):
            counts[index] = sunk.get(index, 0)
            if index in marks:
                first[index], last[index] = marks[index]
        if state.get("corrupt"):
            problems.append("upload corrupt: " + state["corrupt"])
        for task in tasks:
            if task.done() and not task.cancelled():
                problems.append(f"stream task ended early: {task.exception()!r}")
        gap = max(now - (t or begin) for t in last)
        longest = max(longest, gap)
        if problems:
            outcome = "; ".join(problems[:3])
        elif bench.app.poll() is not None:
            outcome = "test app exited"
        elif link.proc.returncode is not None:
            outcome = f"helper exited with code {link.proc.returncode}"
        elif link.conn.is_closed():
            outcome = "client closed the SSH connection"
        elif bench.remote.links[port] != [link] or bench.stamp("http") != stamp:
            outcome = "tunnel was replaced by a reconnect"
        elif gap >= stall_limit:
            outcome = f"a stream made no progress for {stall_limit}s: {[n // 1024 for n in counts]}"
        if outcome:
            break
        while probe_at and elapsed >= probe_at[0]:
            probe_at.pop(0)
            probe_tasks.append(asyncio.create_task(new_connect(f"@{elapsed:.0f}s")))
        if elapsed >= report:
            log(f"  {elapsed:5.1f}s KiB per stream {[n // 1024 for n in counts]} heartbeat round trips {link.heartbeat_delays()[-3:]}")
            report += 20
        if all(first) and min(last) - max(first) >= watch:
            break
        if elapsed > watch + 120:
            outcome = "streams never shared the full interval"
            break
    elapsed = monotonic() - begin
    measured = sum(counts), link.count["up"] - base["up"]      # over the same interval as elapsed
    if probe_tasks and not outcome:
        await asyncio.wait_for(asyncio.gather(*probe_tasks), 130)
    for task in probe_tasks:
        task.cancel()
    await asyncio.gather(*probe_tasks, return_exceptions=True)
    if any(task.done() for task in tasks) or state.get("corrupt"):
        outcome = outcome or "background transfer failed while waiting for CONNECT responses"
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for _, writer in upload_pairs:
        writer.close()
    delays = link.heartbeat_delays()
    total = sum(counts)
    shared = (min(last) - max(first)) if all(first) else 0
    wire_up = link.count["up"] - base["up"]
    wire_down = link.count["down"] - base["down"]
    log(f"RESULT starve dir={direction} streams={streams} rate={rate}: ran {elapsed:.1f}s, shared verified interval {shared:.1f}s, "
        f"payload {total} B = {total / elapsed / 1024:.2f} KiB/s, wire up {wire_up / elapsed / 1024:.2f} KiB/s down {wire_down / elapsed / 1024:.2f} KiB/s")
    log(f"   bytes per stream {counts}, longest wait for verified bytes {longest:.1f}s")
    log(f"   heartbeat round trips (challenge emitted -> reply at helper): n={len(delays)} max={max(delays) if delays else None} all={delays}")
    log(f"   helper pid {link.proc.pid} lifetime {monotonic() - link.started:.1f}s exit={link.proc.returncode}; "
        f"SSH sessions for this port: {len(bench.remote.links[port])}; frames up {dict((k.decode(), v) for k, v in link.frames['up'].items())} "
        f"down {dict((k.decode(), v) for k, v in link.frames['down'].items())}")
    log(f"   new CONNECT under load (tag, handshake s, 1 KiB echo s, result): {probes}")
    if outcome:
        bench.show_logs(10)
    verdict(outcome is None, f"starve dir={direction} n={streams} rate={rate}: " + (outcome or f"no interruption for {shared:.0f}s"))
    if outcome is None:
        verdict(all(not s.broken for s in link.scan.values()), "frame headers parsed throughout")
        verdict(len(probes) == 3 and all(p[3] == "ok" and p[1] <= 25 for p in probes),
                "all three new CONNECT handshakes completed within 25s and returned the correct data")
        verdict(len(delays) >= 2 and max(delays) < 60, f"{len(delays)} heartbeats delivered")
        for label, values in (("up", counts[:downloads]), ("down", counts[downloads:])):
            if not values:
                continue
            verdict(min(values) >= .25 * rate * watch / len(values),
                    f"{label}: every stream got a fair share (min {min(values)} B)")
            verdict(.70 * rate * watch <= sum(values) <= 1.06 * rate * elapsed + 65536,
                    f"{label}: sustained payload {sum(values) / elapsed / 1024:.2f} KiB/s")
        if strict:
            payload, wire = measured
            verdict(.75 * rate * elapsed <= payload <= wire <= 1.06 * rate * elapsed + 65536,
                    f"up: payload {payload} B and wire {wire} B are {payload / rate / elapsed:.1%} and "
                    f"{wire / rate / elapsed:.1%} of the limit")
            verdict(state["probes"] > 0, "http passed loopback verification")
        bench.check_resume()


async def speed(bench, args):
    """Verified useful throughput for each direction, stream count and RTT."""
    port = bench.ports["http"]
    stamp = await bench.ready("http")
    link = bench.link("http")
    state = bench.states["http"]
    serial = 1000
    rows = []

    async def measure(kind, n):
        nonlocal serial
        ids = list(range(serial, serial + n))
        serial += n
        got = dict.fromkeys(ids, 0)
        pulling = kind == "download"
        tasks = []
        pairs = []

        async def pull(index, reader):
            rng = random.Random(index)
            pending = bytearray()
            while data := await reader.read(65536):
                while len(pending) < len(data):
                    pending.extend(rng.randbytes(65536))
                va.require(pending[:len(data)] == data, f"corrupt download {index} at {got[index]}")
                del pending[:len(data)]
                got[index] += len(data)
            raise RuntimeError(f"download {index} ended during throughput test")

        async def push(index, writer):
            rng = random.Random(5000 + index)  # verified by behave() at the local sink
            while True:
                writer.write(rng.randbytes(65536))
                await writer.drain()

        def snapshot():
            va.require("corrupt" not in state, state.get("corrupt"))
            for task in tasks:
                if task.done():
                    task.result()
                    raise RuntimeError("premature end of a transfer")
            data = got if pulling else state.get("sunk", {})
            return [data.get(i, 0) for i in ids]

        try:
            state["go"].clear()
            for i in ids:
                if pulling:
                    name = f"blast{i}.test"
                    state["bulk"][name] = i
                else:
                    name = f"sink{i}.test"
                pairs.append(await asyncio.wait_for(va.open_through("http", port, name), 10))
            state["go"].set()
            for i, (reader, writer) in zip(ids, pairs):
                tasks.append(asyncio.create_task(pull(i, reader) if pulling else push(i, writer)))
            await asyncio.sleep(1.5)
            first, t0 = snapshot(), monotonic()
            await asyncio.sleep(args.seconds)
            last, elapsed = snapshot(), monotonic() - t0
            measured = [b - a for a, b in zip(first, last)]
            va.require(min(measured) > 0, f"{kind}: at least one stream stalled: {measured}")
            va.require(bench.stamp("http") == stamp and bench.remote.links[port] == [link]
                       and link.proc.returncode is None and not link.conn.is_closed(),
                       "Tunnel was replaced during a speed measurement")
            log(f"   {kind} verified bytes per stream {measured} in {elapsed:.2f}s")
            return sum(measured) / elapsed / 2**20
        finally:
            for task in tasks:
                task.cancel()
            for _, writer in pairs:
                writer.transport.abort()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(.8)
            va.require("corrupt" not in state, state.get("corrupt"))

    for delay in args.delays:
        link.delay["up"] = link.delay["down"] = delay / 1000
        await asyncio.sleep(.5)
        for n in (1, 8):
            down = await measure("download", n)
            up = await measure("upload", n)
            old_ceiling = None if not delay else 16 * 16384 / (2 * delay / 1000) / 2**20
            rows.append(dict(delay_ms=delay, rtt_ms=delay * 2, streams=n,
                             download=round(down, 3), upload=round(up, 3),
                             previous_16_frame_ceiling=old_ceiling))
            log(f"RTT={delay * 2} ms, streams={n}, download={down:.3f}, upload={up:.3f} MiB/s")
            threshold = max(args.min_mib, 1.60 if delay == 100 else 0.)
            if threshold:
                verdict(min(down, up) >= threshold,
                        f"RTT={delay * 2} ms, n={n}: minimum {threshold} MiB/s each way")
    verdict(all(not s.broken for s in link.scan.values()), "frame headers parsed throughout")
    verdict(link.proc.returncode is None and bench.remote.links[port] == [link], "same tunnel throughout")
    bench.check_resume()
    log("RESULT speed: " + json.dumps(rows))


HICCUPS = {
    "exit1": [("exit", b"", 1)],
    "exit3": [("exit", b"some other failure\n", 3)],
    "exit126": [("exit", b"bash: line 1: /usr/bin/python3: Permission denied\n", 126)],
    "exit127": [("exit", b"bash: line 1: python3: command not found\n", 127)],
    "exit137": [("exit", b"", 137)],
    "exit137k": [("exit", b"Killed\n", 137)],
    "exit255": [("exit", b"", 255)],
    "permdenied": [("exit", b"-bash: /etc/profile.d/site.sh: Permission denied\n", 1)],
    "permdenied255": [("exit", b"Permission denied\n", 255)],
    "execfail": [("exit", b"exec request failed on channel 0\n", 255)],
    "traceback": [("exit", b"Traceback (most recent call last):\n  File \"<string>\", line 1, in <module>\nMemoryError\n", 1)],
    "syntax": [("exit", b"  File \"<string>\", line 1\n    import base64;exec(\n                       ^\nSyntaxError: unexpected EOF while parsing\n", 1)],
    "pollute": [("stdout", b"Welcome to the jungle\nLast login: today\n", 0)],
    "bind": [("frame", b"E")],
    "five": [("exit", b"bash: line 1: python3: command not found\n", 127)] * 5,
    "nine": [("exit", b"bash: line 1: python3: command not found\n", 127)] * 9,
    "exit0": [("exit", b"", 0)],
    "loginlike1": [("exit", b"git@example.invalid: Permission denied (publickey).\n", 1)],
    "loginlike255": [("exit", b"git@example.invalid: Permission denied (publickey).\n", 255)],
    "hostkeylike255": [("exit", b"Host key verification failed.\n", 255)],
    "hostkeylike1": [("exit", b"Host key verification failed.\n", 1)],
}


async def hiccup_once(bench, case, watch, quiet=False):
    """One working tunnel drops; the next helper start(s) fail as scripted."""
    http, socks = bench.ports["http"], bench.ports["socks5"]
    stamp = bench.stamp("http")
    link = bench.link("http")
    bystander = bench.link("socks5")
    script = HICCUPS[case]
    bench.remote.script[http].extend(script)
    failed_before = bench.remote.failed
    starts_before = len(bench.remote.starts[http])
    bench.new_logs()
    begin = monotonic()
    link.conn.abort()
    lost_resume = None
    recovered = None
    while monotonic() - begin < watch:
        ids = bench.resume()
        if (ids is None or "http" not in ids) and lost_resume is None:
            lost_resume = monotonic() - begin
        if bench.app.poll() is not None:
            break
        if bench.stamp("http") > stamp:
            recovered = monotonic() - begin
            break
        await asyncio.sleep(.1)
    starts = [round(t - begin, 2) for t in bench.remote.starts[http][starts_before:]]
    usable = None
    if recovered is not None:
        stats = dict(rounds=0, bytes=0)
        try:
            await asyncio.wait_for(va.echo_round("http", http, 1 << 17, stats), 30)
            usable = monotonic() - begin
        except Exception as error:      # noqa: BLE001
            log(f"   echo after recovery failed: {error!r}")
    same = bench.remote.links[socks] == [bystander] and bystander.proc.returncode is None
    result = dict(case=case, injected=bench.remote.failed - failed_before, helper_starts_at=starts,
                  recovered=recovered and round(recovered, 2), usable=usable and round(usable, 2),
                  resume=bench.resume(), resume_lost_at=lost_resume and round(lost_resume, 2), bystander_ok=same)
    if not quiet:
        log(f"RESULT hiccup/{case}: {json.dumps(result)}")
        bench.show_logs(8, only="http")
    return result


async def hiccup(bench, args):
    for name in bench.ports:
        await bench.ready(name)
    reader, writer = await va.open_through("socks5", bench.ports["socks5"], "echo.test")
    summary = []
    for case in args.cases:
        for round_index in range(args.rounds):
            # N-7: these remote stderr strings used to be indistinguishable
            # from login failures. Each command here ran *after* SSH login.
            result = await hiccup_once(bench, case, args.watch, quiet=args.rounds > 1)
            ok_bystander = await token_echo(reader, writer)
            summary.append(result)
            if args.rounds > 1 and (result["usable"] is None or result["usable"] > 60):
                log(f"SLOW round {round_index + 1} of hiccup/{case}: {json.dumps(result)}")
                bench.show_logs(12, only="http")
            verdict(result["injected"] == len(HICCUPS[case]) and result["usable"] is not None
                    and result["resume_lost_at"] is None and result["bystander_ok"] and ok_bystander,
                    f"hiccup/{case} round {round_index + 1}: usable after {result['usable']}s, helper starts at {result['helper_starts_at']}, "
                    f"resume kept={result['resume_lost_at'] is None}")
            if result["usable"] is None:
                return summary
            await asyncio.sleep(.5)
    if args.rounds > 1:
        times = sorted(r["usable"] for r in summary if r["usable"])
        log(f"RESULT hiccup rounds: n={len(times)} min={times[0]} median={times[len(times) // 2]} max={times[-1]} all={times}")
    writer.close()
    return summary


async def restorefail(bench, args):
    """The helper fails on the very first start after an app launch (restore path)."""
    port = bench.ports["http"]
    begin = monotonic()
    stamp = await bench.ready("http", timeout=args.watch)
    took = monotonic() - begin
    stats = dict(rounds=0, bytes=0)
    await va.echo_round("http", port, 1 << 17, stats)
    starts = [round(t - bench.launched, 2) for t in bench.remote.starts[port]]
    bench.show_logs(8)
    verdict(bench.remote.failed == args.failures and bench.resume() == ["http"] and stamp > 0,
            f"restore with {args.failures} failed helper start(s): ready after {took:.2f}s, helper starts at {starts}, resume {bench.resume()}")


async def killrestart(bench, args):
    """Kill the test app while it is backing off after helper failures, then relaunch it."""
    port = bench.ports["http"]
    stamp = await bench.ready("http")
    link = bench.link("http")
    bench.remote.script[port].extend(HICCUPS["exit127"] * 3)
    begin = monotonic()
    link.conn.abort()
    while bench.remote.failed < 2:
        require_alive(bench)
        await asyncio.sleep(.05)
    resume_mid = bench.resume()
    app = psutil.Process(bench.app.pid)
    kids = [c for c in app.children() if c.name().lower() == "ssh.exe"]
    bench.stop_app()
    killed = monotonic() - begin
    log(f"test app terminated {killed:.2f}s after the fault, mid-backoff; resume.json={bench.resume()} ssh children then: {[k.pid for k in kids]}")
    resume_after_kill = bench.resume()
    await asyncio.sleep(2)
    bench.launched = monotonic()
    bench.start_app()
    stamp2 = await bench.ready("http", previous=stamp, timeout=90)
    stats = dict(rounds=0, bytes=0)
    await va.echo_round("http", port, 1 << 17, stats)
    starts = [round(t - bench.launched, 2) for t in bench.remote.starts[port] if t >= bench.launched]
    bench.show_logs(8)
    verdict(bench.remote.failed == 3 and resume_mid == ["http"] and resume_after_kill == ["http"]
            and stamp2 > stamp and bench.resume() == ["http"],
            f"killed during backoff and relaunched: restored and usable {monotonic() - bench.launched:.2f}s after relaunch, "
            f"helper starts after relaunch at {starts}, total injected failures {bench.remote.failed}")


def require_alive(bench):
    if bench.app.poll() is not None:
        raise RuntimeError("The test app exited")


async def stopper(bench, args):
    """Conditions that must end automatic recovery, each on a fresh working tunnel."""
    http, socks = bench.ports["http"], bench.ports["socks5"]
    for name in bench.ports:
        await bench.ready(name)
    link = bench.link("http")
    bystander = bench.link("socks5")
    reader, writer = await va.open_through("socks5", socks, "echo.test")
    bench.new_logs()
    mode = args.mode
    before_auth = bench.remote.auth_attempts
    starts = {port: len(times) for port, times in bench.remote.starts.items()}
    before = len(bench.remote.connect_times)
    begin = monotonic()
    if mode == "authfail":
        bench.remote.reject_auth = True
        link.conn.abort()
    elif mode in ("disable", "delete", "retarget"):
        bench.remote.script[http].extend(HICCUPS["exit127"] * 200)
        link.conn.abort()
        while bench.remote.failed < 2:
            require_alive(bench)
            await asyncio.sleep(.05)
        with loop.listen(0) as spare:
            change = {"disable": {"reconnectEnabled": False}, "delete": "delete",
                      "retarget": {"remoteProxyPort": spare.getsockname()[1]}}[mode]
            bench.write_profiles(http=change)
        edited = monotonic() - begin
        log(f"profiles.json rewritten ({mode}) {edited:.2f}s after the fault, during backoff")
    elif mode == "hostkey":
        bench.ssh.close()               # stop listening; the two live connections are aborted below
        await asyncio.sleep(.3)
        other = asyncssh.generate_private_key("ssh-ed25519")
        bench.ssh = await ssh_server(bench.remote, other, bench.public, bench.ssh_port)
        link.conn.abort()
        bystander.conn.abort()
    observed = monotonic() - begin
    await asyncio.sleep(args.watch)
    times = [round(t - begin, 2) for t in bench.remote.connect_times[before:]]
    late = [t for t in times if t > observed + args.watch - 30]
    entries = bench.show_logs(12, only="http")
    resume = bench.resume()
    if mode in ("authfail", "disable", "delete", "retarget"):
        ok = await token_echo(reader, writer)
        same = bench.remote.links[socks] == [bystander] and bystander.proc.returncode is None
    else:
        ok = same = True
    stopped = not late and resume == ([] if mode == "hostkey" else ["socks5"])
    if mode in ("authfail", "hostkey"):
        # Real SSH failures occur before any remote helper command is accepted.
        verdict(bool(times) and all(len(bench.remote.starts[p]) == n for p, n in starts.items()),
                f"{mode}: SSH attempted, no helper command reached the server")
        verdict((bench.remote.auth_attempts > before_auth) == (mode == "authfail"),
                f"{mode}: failed at the expected SSH stage")
    log(f"RESULT stopper/{mode}: SSH connections after the fault at {times}; resume.json={resume}; "
        f"bystander stream ok={ok}, bystander tunnel untouched={same}")
    verdict(stopped and ok and same, f"stopper/{mode}: recovery ended ({len(times)} connection(s), none in the last 30s), "
                                     f"resume record removed, other tunnel unaffected")
    writer.close()


async def slot_round(bench, total, swap, round_index):
    """Each retiring peer gets FIN, closes its own side and immediately opens a replacement."""
    port = bench.ports["http"]
    link = bench.link("http")
    state = bench.states["http"]
    state["drop"] = asyncio.Event()
    keep, retiring, replacements = [], [], []
    before = len(link.events)
    try:
        for index in range(total):
            held = index < total - swap
            pair = await va.open_through("http", port, "hold.test" if held else "drop.test")
            (keep if held else retiring).append(pair)
        original = link.ids("down", b"O", before)
        va.require(len(original) == total, f"Missing helper O ids: {original}")
        old = original[-swap:]
        offset = len(link.events)

        async def reopen(sid, reader, writer):
            # A reset or a write-only half-close is not proof of a valid replacement.
            data = await asyncio.wait_for(reader.read(1), 10)
            va.require(data == b"", f"Expected target FIN on {sid}")
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), 5)
            try:
                pair = await asyncio.wait_for(va.open_through("http", port, "echo.test"), 10)
                replacements.append(pair)  # keep these open until accounting is complete
                return None if await token_echo(*pair, 256, 10) else "corrupt"
            except (OSError, RuntimeError, asyncio.IncompleteReadError) as error:
                return f"{type(error).__name__}: {str(error)[:80]}"

        jobs = [asyncio.create_task(reopen(sid, *pair)) for sid, pair in zip(old, retiring)]
        await asyncio.sleep(.4)
        state["drop"].set()
        results = await asyncio.gather(*jobs, return_exceptions=True)
        # Observe the helper's actual close notifications after the immediate
        # replacements, without artificially serializing the burst around them.
        await asyncio.sleep(.3)
        opened = link.ids("down", b"O", offset)
        rust_x = link.ids("up", b"X", offset)
        reset_new = [sid for sid in rust_x if sid in opened]
        up_fin = set(link.ids("up", b"F", offset))
        down_fin = set(link.ids("down", b"F", offset))
        missing = sorted(set(old) - (up_fin & down_fin))
        bad = [str(result)[:100] for result in results if result is not None]
        report = dict(round=round_index, held=total - swap, retired=old, missing_fin=missing,
                      requested=swap, opened=opened, refused_before_open=swap - len(opened),
                      rust_x=rust_x, rust_x_count=len(rust_x), rust_x_on_new=reset_new,
                      verified=swap - len(bad), errors=bad[:4])
        log("RESULT exchange " + json.dumps(report))
        verdict(not missing, f"{total}/{swap}: FIN observed in both directions for all retired IDs")
        verdict(not bad and len(set(opened)) == swap and not reset_new,
                f"{total}/{swap}: all replacements admitted, verified and free of Rust X")
    finally:
        state["drop"].set()
        for _, writer in retiring + replacements + keep:
            writer.close()
        await asyncio.sleep(1.5)


async def slots(bench, args):
    """Measure genuine overflow separately from a close-and-replace burst."""
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    link.delay["up"] = link.delay["down"] = args.delay / 1000
    held = [await va.open_through("http", port, "hold.test") for _ in range(64)]
    offset = len(link.events)

    async def raw(index):
        reader, writer = await asyncio.wait_for(asyncio.open_connection(HOST, port), 4)
        start = monotonic()
        try:
            writer.write(b"CONNECT echo.test:1 HTTP/1.1\r\n\r\n")
            data = await asyncio.wait_for(reader.read(64), 6)
            return index, monotonic() - start, "closed" if not data else "ANSWERED"
        except TimeoutError:
            return index, monotonic() - start, "HUNG"
        except ConnectionError:
            return index, monotonic() - start, "reset"
        finally:
            writer.close()

    # None of the 64 active connections is closing. The extra sockets cannot
    # legitimately become SSH streams, so neither O nor Rust X should occur.
    extra = await asyncio.gather(*(raw(i) for i in range(65, 133)))
    quick = sum(t < .3 for _, t, _ in extra)
    waited = sum(.35 <= t <= 1.5 for _, t, _ in extra)
    opened = link.ids("down", b"O", offset)
    rust_x = link.ids("up", b"X", offset)
    log(f"RESULT overload: 64 live + 68 new, waited={waited}, immediate={quick}, "
        f"helper O={opened}, Rust X={rust_x}")
    verdict(waited == 64 and quick == 4 and not opened and not rust_x
            and all(outcome in ("closed", "reset") for _, _, outcome in extra),
            "64 queued connections expired, four over capacity refused immediately")
    pending = asyncio.create_task(va.open_through("http", port, "echo.test"))
    await asyncio.sleep(.15)
    held.pop()[1].close()
    pair = await asyncio.wait_for(pending, 8)
    verdict(await token_echo(*pair, 256), "queued connection promoted after a valid close")
    for _, writer in held + [pair]:
        writer.close()
    await asyncio.sleep(1.5)
    for iteration in range(args.rounds):
        await slot_round(bench, 64, 64, iteration + 1)
    fresh = [await va.open_through("http", port, "echo.test") for _ in range(64)]
    replies = await asyncio.gather(*(token_echo(*pair, 256, 10) for pair in fresh))
    for _, writer in fresh:
        writer.close()
    verdict(all(replies), "all 64 slots carried verified data after the bursts")
    verdict(link.proc.returncode is None and bench.remote.links[port] == [link],
            "no reconnect during capacity checks")


async def churnapp(bench, args):
    """Small opt-in resource check. No system-wide connection enumeration."""
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    app = psutil.Process(bench.app.pid)
    helper = psutil.Process(link.proc.pid)
    initial = {}
    done = 0

    def sample():
        return {name: (proc.memory_info().rss, proc.num_threads(), proc.num_handles())
                for name, proc in (("app", app), ("helper", helper))}

    def check():
        now = sample()
        for name, (rss, threads, handles) in now.items():
            r0, t0, h0 = initial[name]
            va.require(rss <= r0 + (64 << 20) and threads <= t0 + 16 and handles <= h0 + 128,
                       f"Resource ceiling exceeded in fixture {name}: {now}")
        return now

    async def once(index):
        nonlocal done
        reader, writer = await asyncio.wait_for(va.open_through("http", port, "echo.test"), 5)
        try:
            va.require(await token_echo(reader, writer, 1024, 5), f"corrupt echo {index}")
            if index % 3 == 0:
                writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                                          struct.pack("HH", 1, 0))
            done += 1
        finally:
            writer.close()

    initial = sample()
    start = monotonic()
    # At most four active, five starts/s total, 256 attempts and 60s.
    # There are no tasks that keep generating connections after a failure.
    async with asyncio.timeout(70):
        async with asyncio.TaskGroup() as group:
            jobs = deque()
            for index in range(args.total):
                if monotonic() - start >= min(60, args.watch):
                    break
                if len(jobs) == args.streams:
                    await jobs.popleft()
                check()
                jobs.append(group.create_task(once(index)))
                await asyncio.sleep(args.pace / 1000)
    await asyncio.sleep(3)
    final = check()
    for name, (rss, threads, handles) in final.items():
        r0, t0, h0 = initial[name]
        verdict(rss <= r0 + ((40 if name == "app" else 12) << 20)
                and threads <= t0 + (8 if name == "app" else 1) and handles <= h0 + 60,
                f"{name} after {done} bounded requests: {initial[name]} -> {final[name]}")
    await va.echo_round("http", port, 1 << 20, dict(rounds=0, bytes=0))
    verdict(done > 0 and bench.remote.links[port] == [link] and link.proc.returncode is None,
            f"{done} short requests and final 1 MiB verified")


async def probes(bench, args):
    """Configured port is reachable but is not a usable proxy, or the proxy is down."""
    await bench.ready("control", timeout=30)
    begin = monotonic()
    await asyncio.sleep(args.watch)
    entries = bench.new_logs()
    for name in bench.full:
        port = bench.ports[name]
        msgs = []
        for level, profile, message in entries:
            if profile == name and message not in msgs and "原因" not in str(message):
                msgs.append(message)
        log(f"  {name:9s} helper sessions {len(bench.remote.links[port])}, local accepts {bench.states[name]['accepted']}, "
            f"ready={bench.stamp(name) > 0}; messages: {[str(m)[:70] for m in msgs[:3]]}")
    for name in ("mute", "banner", "echoing", "slow4", "closed", "http404"):
        verdict(not bench.remote.links[bench.ports[name]] and bench.stamp(name) == 0,
                f"'{name}' on the configured port is not accepted as a proxy (no SSH session started)")
    for name in ("http403", "http502", "http503", "http407"):
        await bench.ready(name, timeout=10)
        await va.echo_round("http", bench.ports[name], 65536, dict(rounds=0, bytes=0), auth=name == "http407")
        verdict(bench.states[name]["probes"] >= 1, f"{name}: probed and verified 64 KiB through configured proxy")
    verdict(bench.states["http404"]["probes"] >= 1, "HTTP 404 probe was actually issued")
    # the missing proxy appears: the profile must come up by itself and carry data
    await bench.start_proxy("closed", bench.proxy_ports["closed"], "ok")
    began = monotonic()
    await bench.ready("closed", timeout=90)
    stats = dict(rounds=0, bytes=0)
    await va.echo_round("http", bench.ports["closed"], 65536, stats)
    verdict(True, f"proxy started later: tunnel came up {monotonic() - began:.1f}s after the proxy appeared and echoed 64 KiB")
    verdict(not bench.remote.unexpected, "no unexpected SSH request")


async def oneway(bench, args):
    """One direction of the link dies while traffic is flowing in both directions."""
    http, socks = bench.ports["http"], bench.ports["socks5"]
    stamps = {name: await bench.ready(name) for name in bench.ports}
    victim, bystander = bench.link("http"), bench.link("socks5")
    state = bench.states["http"]
    state["go"].set()
    tasks = []

    received = [0, 0]

    async def pull(index, reader, writer):
        rng = random.Random(index)
        pending = bytearray()
        try:
            while data := await reader.read(65536):
                while len(pending) < len(data):
                    pending.extend(rng.randbytes(65536))
                va.require(pending[:len(data)] == data, "Bad download during one-way fault")
                del pending[:len(data)]
                received[index] += len(data)
        except OSError:
            pass
        finally:
            writer.close()

    async def push(index, reader, writer):
        rng = random.Random(5000 + index)
        try:
            while True:
                writer.write(rng.randbytes(65536))
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    victim.rate["up"] = victim.rate["down"] = 400000
    for index in range(2):
        state["bulk"][f"blast{index}.test"] = index
        tasks.append(asyncio.create_task(pull(index, *await va.open_through("http", http, f"blast{index}.test"))))
        tasks.append(asyncio.create_task(push(index, *await va.open_through("http", http, f"sink{index}.test"))))
    reader, writer = await va.open_through("socks5", socks, "echo.test")
    await asyncio.sleep(14)
    va.require(all(received) and all(state.get("sunk", {}).get(i) for i in range(2))
               and not state.get("corrupt") and not any(t.done() for t in tasks),
               "Both directions must be carrying valid data before the fault")
    fault = monotonic()
    victim.drop[args.dir] = True
    log(f"FAULT: '{args.dir}' bytes are discarded while 2 downloads and 2 uploads run; the other direction stays healthy")
    seen = dict(exit=None, gone=None, ready=None, usable=None)
    while monotonic() - fault < 200:
        now = monotonic() - fault
        if not await token_echo(reader, writer):
            raise RuntimeError("Bystander stream was disrupted")
        if seen["exit"] is None and victim.proc.returncode is not None:
            seen["exit"] = round(now, 2)
            log(f"  +{now:6.2f}s helper exited with code {victim.proc.returncode} (remote port released)")
        if seen["gone"] is None and victim.conn.is_closed():
            seen["gone"] = round(now, 2)
            log(f"  +{now:6.2f}s client closed the faulty SSH connection")
        if bench.stamp("http") > stamps["http"]:
            seen["ready"] = round(now, 2)
            stats = dict(rounds=0, bytes=0)
            await va.echo_round("http", http, 1 << 18, stats)
            seen["usable"] = round(monotonic() - fault, 2)
            break
        await asyncio.sleep(.25)
    for task in tasks:
        task.cancel()
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    verdict(not state.get("corrupt") and not any(isinstance(x, Exception) for x in outcomes),
            "all bytes received before the fault cut the streams were correct")
    log(f"RESULT oneway/{args.dir} under load: port released +{seen['exit']}, client gave up +{seen['gone']}, reconnected +{seen['ready']}, "
        f"usable +{seen['usable']}; data frames after the fault could not renew the lease "
        f"(frames up {dict((k.decode(), v) for k, v in victim.frames['up'].items())}, down {dict((k.decode(), v) for k, v in victim.frames['down'].items())})")
    verdict(seen["usable"] is not None and seen["exit"] is not None and seen["exit"] <= 61,
            f"oneway/{args.dir}: helper released the port within one lease ({seen['exit']}s) and the tunnel recovered")
    verdict(bench.remote.links[socks] == [bystander] and bench.stamp("socks5") == stamps["socks5"], "unrelated tunnel untouched")
    writer.close()


async def silent(bench, args):
    """The SSH session is accepted but the remote command never produces a byte."""
    port = bench.ports["http"]
    stamp = await bench.ready("http")
    link = bench.link("http")
    bench.remote.script[port].append(("hang", 400))
    bench.new_logs()
    begin = monotonic()
    link.conn.abort()
    recovered = None
    # N-4: the previous 180s idle limit now only applies before login.
    while monotonic() - begin < 40 + 2 * args.interval:
        require_alive(bench)
        if bench.stamp("http") > stamp:
            recovered = monotonic() - begin
            break
        await asyncio.sleep(.25)
    starts = [round(t - begin, 2) for t in bench.remote.starts[port][1:]]
    bench.show_logs(8)
    log(f"RESULT silent: helper starts at {starts}; tunnel connected again after {recovered and round(recovered, 2)}s; resume {bench.resume()}")
    durations = bench.remote.silent_seconds
    verdict(len(durations) == 1 and 13.5 <= durations[0] <= 20,
            f"silent session ended about 15s after command dispatch: {durations}")
    verdict(recovered is not None and len(starts) >= 2 and bench.resume() == ["http"],
            "a silent remote command ended in a retry")
    if recovered is not None:
        await va.echo_round("http", port, 65536, dict(rounds=0, bytes=0))


async def busy(bench, args):
    """Someone else holds the remote port for a long time after a disconnect."""
    port = bench.ports["http"]
    stamp = await bench.ready("http")
    link = bench.link("http")
    bench.new_logs()
    before = len(bench.remote.starts[port])
    logins = len(bench.remote.connect_times)
    begin = monotonic()
    link.conn.abort()
    while link.proc.returncode is None:
        await asyncio.sleep(.01)
    holder = socket.socket()
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    holder.bind((HOST, port))
    holder.listen(1)
    log(f"an unrelated listener took port {port} {monotonic() - begin:.2f}s after the disconnect and keeps it for {args.watch}s")
    try:
        await asyncio.sleep(args.watch)
    finally:
        holder.close()
    released = monotonic() - begin
    starts = [round(t - begin, 1) for t in bench.remote.starts[port][before:]]
    gaps = [round(b - a, 1) for a, b in zip(starts, starts[1:])]
    early = [g for s, g in zip(starts[1:], gaps) if s <= 60]
    late = [g for s, g in zip(starts[1:], gaps) if s > 75]
    log(f"helper starts while the port was held: {starts}")
    log(f"gaps between attempts: first 60s {early}; later {late}")
    require_alive(bench)
    stamp2 = await bench.ready("http", previous=stamp, timeout=90)
    back = monotonic() - begin
    stats = dict(rounds=0, bytes=0)
    await va.echo_round("http", port, 1 << 17, stats)
    bench.show_logs(6)
    log(f"RESULT busy: {len(starts)} attempts in {released:.0f}s ({len(bench.remote.connect_times) - logins} SSH logins); "
        f"port released at +{released:.1f}s, tunnel back at +{back:.1f}s ({back - released:.1f}s after the release); resume {bench.resume()}")
    verdict(bool(early) and max(early) <= args.interval + 2.5, f"first minute: retries at the configured interval (gaps {early})")
    verdict(bool(late) and min(late) >= 55, f"after the first minute: backed off to about 60s (gaps {late})")
    verdict(stamp2 > stamp and bench.resume() == ["http"], "recovered on the original port once it was free, resume record kept")


async def replace(bench, args):
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    link.delay["up"] = link.delay["down"] = args.delay / 1000
    matrix = [(64, 4), (64, 8), (64, 16), (64, 32), (64, 64),
              (48, 16), (48, 32), (32, 32), (16, 16)]
    for total, swap in matrix:
        for iteration in range(args.rounds):
            await slot_round(bench, total, swap, iteration + 1)
    verdict(all(not s.broken for s in link.scan.values()), "complete frame accounting")
    verdict(link.proc.returncode is None and bench.remote.links[port] == [link],
            "tunnel stayed up during replacement bursts")


SPECS = {
    "replace": dict(http=("http", "ok")),
    "busy": dict(http=("http", "ok")),
    "starve": dict(http=("http", "ok")),
    "speed": dict(http=("http", "ok")),
    "hiccup": dict(http=("http", "ok"), socks5=("socks5", "ok")),
    "restorefail": dict(http=("http", "ok")),
    "killrestart": dict(http=("http", "ok")),
    "stopper": dict(http=("http", "ok"), socks5=("socks5", "ok")),
    "slots": dict(http=("http", "ok")),
    "churnapp": dict(http=("http", "ok")),
    "probes": dict(control=("http", "ok"), mute=("http", "mute"), banner=("socks5", "banner"), echoing=("socks5", "echoing"),
                   slow4=("http", "slow4"), http403=("http", "http403"), http502=("http", "http502"),
                   http503=("http", "http503"), http404=("http", "http404"), http407=("http", "http407"),
                   closed=("http", "closed")),
    "oneway": dict(http=("http", "ok"), socks5=("socks5", "ok")),
    "silent": dict(http=("http", "ok")),
}
RUN = dict(replace=replace, busy=busy, starve=starve, speed=speed, hiccup=hiccup, restorefail=restorefail, killrestart=killrestart, stopper=stopper,
           slots=slots, churnapp=churnapp, probes=probes, oneway=oneway, silent=silent)


async def main(args):
    with tempfile.TemporaryDirectory(prefix="sshnet_r3_") as temp:
        bench = Bench(args.exe.resolve(strict=True), args.identifier, Path(temp), SPECS[args.scenario], args.interval)
        try:
            await bench.setup()
            if args.scenario == "speed":
                bench.write_profiles(http=dict(flowControl="throughput"))
            if args.scenario == "silent":
                bench.write_profiles(http=dict(helperStartupTimeoutSeconds=15))
            if args.scenario == "restorefail":
                bench.remote.script[bench.ports["http"]].extend(HICCUPS[args.cases[0]] * args.failures)
            bench.launched = monotonic()
            bench.start_app()
            async with asyncio.timeout(args.limit):
                await RUN[args.scenario](bench, args)
            require_alive(bench)
            if bench.remote.unexpected:
                verdict(False, f"unexpected SSH request {bench.remote.unexpected}")
        except Exception as error:      # noqa: BLE001
            FAILS.append(f"{type(error).__name__}: {error}")
            log(f"ERROR {type(error).__name__}: {error}")
            with suppress(Exception):
                bench.show_logs(15)
        finally:
            await bench.teardown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=sorted(SPECS))
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--identifier", required=True)
    parser.add_argument("--interval", type=int, default=3)
    parser.add_argument("--streams", type=int, default=8)
    parser.add_argument("--rate", type=int, default=32768, help="bytes per second per throttled direction")
    parser.add_argument("--dir", default="up", choices=("up", "down", "both"))
    parser.add_argument("--watch", type=int)
    parser.add_argument("--limit", type=int, default=540)
    parser.add_argument("--delays", type=int, nargs="+", default=[0, 25, 50, 100], help="one-way ms")
    parser.add_argument("--seconds", type=int, default=6, help="measurement time after 1.5s of warm-up")
    parser.add_argument("--min-mib", type=float, default=0, help="extra MiB/s minimum for each speed case")
    parser.add_argument("--delay", type=int, default=0, help="one-way ms for slots and replace")
    parser.add_argument("--cases", nargs="+", choices=sorted(HICCUPS), default=["exit127"])
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--failures", type=int, default=1)
    parser.add_argument("--mode", choices=("authfail", "disable", "delete", "retarget", "hostkey"), default="authfail")
    parser.add_argument("--bounded-churn", action="store_true")
    parser.add_argument("--total", type=int, default=128)
    parser.add_argument("--pace", type=int, default=250, help="delay between short requests, in ms")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Use the isolated Windows smoke build")
    if args.watch is None:
        args.watch = {"busy": 150, "churnapp": 45, "probes": 15}.get(args.scenario, 120)
    if not (1 <= args.streams <= 32 and 4096 <= args.rate <= 16 << 20 and 3 <= args.interval <= 3600
            and 1 <= args.watch <= args.limit <= 1200 and 1 <= args.rounds <= 3 and 1 <= args.failures <= 9
            and 1 <= len(args.delays) <= 8 and all(0 <= d <= 500 for d in args.delays)
            and 0 <= args.delay <= 500 and 3 <= args.seconds <= 30 and 0 <= args.min_mib < 10000):
        parser.error("Parameters outside the fixture bounds. See tests/regression/README.md")
    if args.scenario == "starve" and (args.watch < 30 or (args.dir == "both" and args.streams < 2)):
        parser.error("Use --watch >= 30, and at least two streams for both directions")
    if args.scenario == "oneway" and args.dir == "both":
        parser.error("Choose up or down for a one-way fault")
    if args.scenario == "churnapp" and not (args.bounded_churn and args.streams <= 4
            and 1 <= args.total <= 256 and 200 <= args.pace <= 2000 and args.watch <= 60):
        parser.error("Short connections disabled. Bounded mode requires --bounded-churn --streams 1..4, "
                     "1..256 requests, interval 200..2000 ms, --watch <= 60")
    print(sys.version.split()[0], args.scenario, flush=True)
    asyncio.run(main(args))
    log(f"SUMMARY {args.scenario}: " + ("ALL CHECKS PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}"))
    sys.exit(1 if FAILS else 0)
