"""Flow control tests for a disposable Windows desktop build.

Uses the R3 loopback SSH fixture, the repository helper and a private app ID.
Read tests/regression/README.md before running. No host network settings are changed.
"""

import argparse
import asyncio
import collections
import hashlib
import json
import os
import random
import socket
import struct
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from time import monotonic

import asyncssh
import psutil

ROOT = Path(__file__).resolve().parents[2]
for part in ("tests/regression", "tests"):
    sys.path.insert(0, str(ROOT / part))
import verify_app as va          # noqa: E402
import ssh_loopback as loop      # noqa: E402
import extra_app as xa           # noqa: E402

HOST = xa.HOST
log = va.log
FAILS = xa.FAILS
verdict = xa.verdict
MIB = 2 ** 20
FLOW = {"stable": 16, "weakNetwork": 8, "throughput": 64}
MIX = {"http": "stable", "fast": "throughput", "weak": "weakNetwork", "oldon": "stable", "oldoff": "stable"}


def check_image(exe):
    # fresh_config() separately checks the exact ID and all SSH isolation flags.
    if sys.platform != "win32" or HOST != "127.0.0.1":
        sys.exit("This fixture requires Windows and IPv4 loopback")
    helper = (ROOT / "src-tauri" / "src" / "lease_helper.py").read_bytes()
    image = exe.read_bytes()
    va.require(helper in image and b"--weak-network" in image, "Rebuild the release candidate isolated executable")


def configure(bench, args, modes):
    """Let the R3 benchmark verify the helper bytes and per-profile command."""
    original = bench.write_profiles

    def write_profiles(**overrides):
        for name, mode in modes.items():
            if overrides.get(name) == "delete":
                continue
            opts = {"allowUnverifiedProxy": False, "flowControl": mode}
            if args.helper_timeout:
                opts["helperStartupTimeoutSeconds"] = args.helper_timeout
            overrides[name] = {**opts, **(overrides.get(name) or {})}
        original(**overrides)
        # Recreate both old bool variants, with no new flowControl field.
        if args.scenario == "mix":
            path = bench.config / "profiles.json"
            profiles = loop.read_live_json(path)
            for profile in profiles:
                if profile["id"] in ("oldon", "oldoff"):
                    profile.pop("flowControl", None)
                    profile["limitInFlight"] = profile["id"] == "oldon"
            path.write_text(json.dumps(profiles), encoding="utf-8")

    bench.write_profiles = write_profiles
    bench.write_profiles()


# ------------------------------------------------------------------ the link
class Link2(xa.Link):
    """xa.Link with a pause gate, run-time adjustable rate and in-flight accounting."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.pause = dict(up=False, down=False)
        self.dsent = dict(up=0, down=0)     # D frames leaving the sender
        self.gseen = dict(up=0, down=0)     # their G reaching the sender again
        self.peak = dict(up=0, down=0)
        self.highest = dict(up=0, down=0)          # never reset: for the 16-frame cap check
        self.inflight = dict(up=collections.deque(), down=collections.deque())   # payload sizes of unacknowledged D
        self.peak_bytes = dict(up=0, down=0)
        self.armed = None
        self.bytes_sent = dict(up=0, down=0)
        self.fault = asyncio.Event()
        self.fault_at = None
        self.at_fault = None
        self.limited_bytes = dict(up=0, down=0)
        self.xseen = dict(up=0, down=0)
        self.await_w = dict(up=collections.defaultdict(int), down=collections.defaultdict(int))
        for direction, mark in (("up", "a"), ("down", "p")):
            self.scan[direction + "_src"] = xa.Scan(
                lambda k, s, n, t, d=direction, m=mark: self.src(d, k, s, n, t, m))

    def src(self, direction, kind, sid, size, now, mark):
        if kind == b"D":
            self.bytes_sent[direction] += size
            self.inflight[direction].append(size)
            total = sum(self.inflight[direction])
            if total > self.peak_bytes[direction]:
                self.peak_bytes[direction] = total
        elif kind == b"X":
            self.xseen[direction] += 1
        if kind == b"D":
            self.await_w[direction][sid] += 1
        elif kind == b"W":
            self.await_w["up" if direction == "down" else "down"][sid] -= 1
        self.seen(direction, kind, now, mark, sid=sid)
        if self.armed and kind == b"D":
            _, _, want, floors = self.armed
            if all(len(self.inflight[d]) >= n and sum(self.inflight[d]) >= floors[d]
                   for d, n in want.items()):
                self.fire(now)

    def arm(self, dirs, rate, want, floors):
        self.fault = asyncio.Event()
        self.armed = (dirs, rate, want, floors)

    def fire(self, now):
        dirs, rate, _, _ = self.armed
        self.armed = None
        self.at_fault = {d: (len(self.inflight[d]), sum(self.inflight[d])) for d in ("up", "down")}
        for d in dirs:
            self.rate[d] = rate
        self.fault_at = now
        self.fault.set()

    def flight(self, direction):
        return self.dsent[direction] - self.gseen[direction]

    def seen(self, direction, kind, now, mark, tally=True, sid=None):
        super().seen(direction, kind, now, mark, tally, sid)
        if kind == b"D" and mark in ("p", "a"):
            self.dsent[direction] += 1
            if self.flight(direction) > self.peak[direction]:
                self.peak[direction] = self.flight(direction)
            if self.flight(direction) > self.highest[direction]:
                self.highest[direction] = self.flight(direction)
        elif kind == b"G" and mark in ("pd", "ad"):
            # A G travelling down acknowledges data that travelled up, and vice versa.
            other = "up" if direction == "down" else "down"
            self.gseen[other] += 1
            if self.inflight[other]:
                self.inflight[other].popleft()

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
                    queue.put_nowait((now + (random.uniform(0, JITTER[0]) if JITTER[0] else 0), data))
                    if held > self.CAP:
                        space.clear()
                        await space.wait()
            except (ConnectionError, asyncssh.Error, OSError):
                pass
            finally:
                queue.put_nowait(None)

        async def deliver():
            nonlocal held
            tokens, last = 0.0, monotonic()
            while True:
                item = await queue.get()
                if item is None:
                    break
                at, data = item
                offset = 0
                while offset < len(data):
                    wait = at + self.delay[direction] - monotonic()
                    if wait > 0:
                        await asyncio.sleep(min(wait, .05))
                        continue
                    if self.pause[direction]:
                        await asyncio.sleep(.02)
                        tokens, last = 0.0, monotonic()
                        continue
                    rate = self.rate[direction]
                    if rate:
                        step = min(len(data) - offset, 4096)
                        now = monotonic()
                        tokens = min(tokens + (now - last) * rate, max(rate * .25, 4096.0))
                        last = now
                        if tokens < step:
                            await asyncio.sleep(min(.02, (step - tokens) / rate))
                            continue
                        tokens -= step
                    else:
                        step = len(data) - offset
                        tokens, last = 0.0, monotonic()
                    part = data[offset:offset + step]
                    offset += step
                    if self.drop[direction]:
                        continue
                    try:
                        # Account for a G before yielding, so the D it releases cannot be seen first.
                        dst.feed(part, monotonic())
                        await write(part)
                    except (ConnectionError, asyncssh.Error, OSError):
                        continue
                    self.count[direction] += len(part)
                    if rate:
                        self.limited_bytes[direction] += len(part)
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


class Remote2(xa.Remote):
    """Adds: ('delay', seconds) = the remote shell is slow before the helper starts."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.delayed = []
        self.auth_delay = 0.0
        self.allow_forward = False
        self.forwards = []
        self.allowed = set(self.links)

    def forward(self, conn, host, port):
        if self.allow_forward and host == HOST and port in self.allowed:
            self.forwards.append((host, port, monotonic()))
            return True
        return super().forward(conn, host, port)

    async def dispatch(self, session):
        port = self.commands.get(session.command)
        if self.allow_forward:
            self.unexpected.append(("unexpected exec in standard mode", port))
            session.exit(1)
            return
        if port is not None and self.script[port] and self.script[port][0][0] == "delay":
            seconds = self.script[port].popleft()[1]
            conn = session.get_extra_info("connection")
            began = monotonic()
            with suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(conn.wait_closed(), seconds)
            self.delayed.append((round(began - T_APP[0], 2), round(monotonic() - began, 2), conn.is_closed()))
            if conn.is_closed():
                return
        await super().dispatch(session)


def ssh_server2(remote, host_key, public, port=0):
    class Server(asyncssh.SSHServer):
        def connection_made(self, conn):
            self.conn = conn
            remote.connected(conn)

        async def begin_auth(self, username):
            if remote.auth_delay:
                await asyncio.sleep(remote.auth_delay)
            return True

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


JITTER = [0.0]      # extra one-way delay per chunk, uniform 0..JITTER seconds (head-of-line, as on TCP)
xa.Link = Link2
xa.Remote = Remote2
xa.ssh_server = ssh_server2
T_APP = [monotonic()]

_prev = va.behave


async def behave(name, reader, writer, state):
    head = name.split(".")[0]
    if head.startswith("gate") and head[4:].isdigit():      # pausable seeded producer
        rng = random.Random(int(head[4:]))
        gate = state["gate"]
        while True:
            await gate.wait()
            writer.write(rng.randbytes(65536))
            await writer.drain()
    elif name == "stall.test":                              # accepts, never reads
        writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
        writer.transport.pause_reading()
        await asyncio.sleep(3600)
    elif head.startswith("hold") and head[4:].isdigit():    # no reads for N s, then digest the whole request
        writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
        writer.transport.pause_reading()
        await asyncio.sleep(int(head[4:]))
        writer.transport.resume_reading()
        digest = hashlib.sha256()
        while data := await reader.read(65536):
            digest.update(data)
        writer.write(digest.digest() + va.TAIL)
        await writer.drain()
    elif head.startswith("sip") and head[3:].isdigit():     # read N bytes/s for 75 s, then fast, then digest
        rate = int(head[3:])
        writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        writer.transport.pause_reading()
        digest = hashlib.sha256()
        end = monotonic() + 75
        while monotonic() < end:
            writer.transport.resume_reading()
            data = await reader.read(2048)
            writer.transport.pause_reading()
            if not data:
                break
            digest.update(data)
            await asyncio.sleep(len(data) / rate)
        writer.transport.resume_reading()
        while data := await reader.read(65536):
            digest.update(data)
        writer.write(digest.digest() + va.TAIL)
        await writer.drain()
    elif head.startswith("wait") and head[4:].isdigit():    # read to EOF, stay silent N s, then reply
        digest = hashlib.sha256()
        while data := await reader.read(65536):
            digest.update(data)
        await asyncio.sleep(int(head[4:]))
        writer.write(digest.digest() + va.TAIL)
        await writer.drain()
    else:
        if head.startswith("sink") and "park" in state:
            state["park"][int(head[4:])] = writer.transport
        await _prev(name, reader, writer, state)


va.behave = behave


# -------------------------------------------------------------- measurements
def procs(bench, link=None):
    out = {}
    with suppress(psutil.Error):
        app = psutil.Process(bench.app.pid)
        out["app"] = [app]
        out["ssh"] = [c for c in app.children(recursive=True) if c.name().lower() == "ssh.exe"]
    if link is not None and link.proc is not None:
        with suppress(psutil.Error):
            out["helper"] = [psutil.Process(link.proc.pid)]
    out["harness"] = [psutil.Process()]
    return out


def cpu(ps):
    out = {}
    for name, items in ps.items():
        total = 0.0
        for proc in items:
            with suppress(psutil.Error):
                times = proc.cpu_times()
                total += times.user + times.system
        out[name] = total
    return out


def rss(ps):
    out = {}
    for name, items in ps.items():
        total = 0
        for proc in items:
            with suppress(psutil.Error):
                total += proc.memory_info().rss
        out[name] = round(total / MIB, 1)
    return out


def shape(ps):
    out = {}
    for name in ("app", "helper", "ssh"):
        for proc in ps.get(name, []):
            with suppress(psutil.Error):
                out[name] = (round(proc.memory_info().rss / MIB, 1), proc.num_threads(), proc.num_handles())
    return out


class Flows:
    """Seeded bulk transfers whose useful bytes are counted only after verification
    at the receiving end (remote client for downloads, local sink for uploads)."""

    serial = 1000

    def __init__(self, bench, name="http"):
        self.bench = bench
        self.port = bench.ports[name]
        self.state = bench.states[name]
        self.gate = self.state.setdefault("gate", asyncio.Event())
        self.gate.set()
        self.got = {}
        self.up_ids = []
        self.tasks = []
        self.writers = []

    async def start(self, downloads, uploads):
        for _ in range(downloads):
            index = Flows.serial
            Flows.serial += 1
            reader, writer = await asyncio.wait_for(va.open_through("http", self.port, f"gate{index}.test"), 20)
            self.got[index] = 0
            self.writers.append(writer)
            self.tasks.append(asyncio.create_task(self.pull(index, reader)))
        for _ in range(uploads):
            index = Flows.serial
            Flows.serial += 1
            reader, writer = await asyncio.wait_for(va.open_through("http", self.port, f"sink{index}.test"), 20)
            self.up_ids.append(index)
            self.writers.append(writer)
            self.tasks.append(asyncio.create_task(self.push(index, writer)))

    async def pull(self, index, reader):
        rng = random.Random(index)
        pending = bytearray()
        while data := await reader.read(65536):
            while len(pending) < len(data):
                pending.extend(rng.randbytes(65536))
            if pending[:len(data)] != data:
                raise RuntimeError(f"corrupt download {index} at {self.got[index]}")
            del pending[:len(data)]
            self.got[index] += len(data)
        raise RuntimeError(f"download {index} ended at {self.got[index]}")

    async def push(self, index, writer):
        rng = random.Random(5000 + index)
        while True:
            await self.gate.wait()
            writer.write(rng.randbytes(65536))
            await writer.drain()

    def counts(self):
        sunk = self.state.get("sunk", {})
        return list(self.got.values()), [sunk.get(i, 0) for i in self.up_ids]

    def problem(self):
        if "corrupt" in self.state:
            return "CORRUPT " + str(self.state["corrupt"])
        for task in self.tasks:
            if task.done() and not task.cancelled():
                return f"transfer ended: {task.exception()!r}"[:160]
        return None

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        for writer in self.writers:
            with suppress(Exception):
                writer.transport.abort()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await asyncio.sleep(.8)


def loss(bench, link, port):
    if bench.app.poll() is not None:
        return "test app exited"
    if link is None:
        return None
    if link.proc is not None and link.proc.returncode is not None:
        return f"helper exited with code {link.proc.returncode}"
    if link.conn.is_closed():
        return "client closed the SSH connection"
    if bench.remote.links[port][-1] is not link:
        return "tunnel was replaced by a reconnect"
    return None


async def measure(bench, link, kind, n, warm, seconds):
    flows = Flows(bench)
    try:
        await flows.start(n if kind in ("download", "both") else 0, n if kind in ("upload", "both") else 0)
        await asyncio.sleep(warm)
        why = flows.problem() or loss(bench, link, flows.port)
        va.require(not why, f"{kind} n={n}: {why}")
        ps = procs(bench, link)
        if link is not None:
            link.peak = dict(up=0, down=0)
        c0, (d0, u0), t0 = cpu(ps), flows.counts(), monotonic()
        await asyncio.sleep(seconds)
        (d1, u1), elapsed, c1 = flows.counts(), monotonic() - t0, cpu(ps)
        why = flows.problem() or loss(bench, link, flows.port)
        va.require(not why, f"{kind} n={n}: {why}")
        down = [b - a for a, b in zip(d0, d1)]
        up = [b - a for a, b in zip(u0, u1)]
        return dict(kind=kind, n=n, down=round(sum(down) / elapsed / MIB, 3), up=round(sum(up) / elapsed / MIB, 3),
                    stalled=sum(1 for v in down + up if v == 0),
                    win_app=link.peak["up"] if link else None, win_helper=link.peak["down"] if link else None,
                    cpu={k: round((c1[k] - c0[k]) / elapsed, 2) for k in c0}, rss=rss(ps))
    finally:
        await flows.stop()


def med(values):
    values = sorted(values)
    return values[len(values) // 2] if values else None


async def run_matrix(bench, link, args, set_delay, tag):
    rows = []
    for rtt in args.rtts:
        set_delay(rtt / 2000)
        await asyncio.sleep(.5)
        warm = max(2.0, 10 * rtt / 1000)
        seconds = max(float(args.seconds), 12 * rtt / 1000)
        for n in args.ns:
            for kind in args.kinds:
                samples = []
                for _ in range(args.repeats):
                    samples.append(await measure(bench, link, kind, n, warm, seconds))
                total = [round(s["down"] + s["up"], 3) for s in samples]
                row = dict(tag=tag, rtt=rtt, n=n, kind=kind, median=med(total), min=min(total), max=max(total),
                           down=[s["down"] for s in samples], up=[s["up"] for s in samples],
                           win_app=[s["win_app"] for s in samples], win_helper=[s["win_helper"] for s in samples],
                           stalled=[s["stalled"] for s in samples], cpu=samples[-1]["cpu"], rss=samples[-1]["rss"])
                rows.append(row)
                log("CELL " + json.dumps(row))
                verdict(not any(row["stalled"]), f"{rtt} ms {kind}: progress on every stream")
                if link is not None and rtt >= 200 and n == 1:
                    # Require at least the old 16-frame floor on Stable, half
                    # that on Weak Network, and twice that on High Throughput.
                    frames = {"stable": 16, "weakNetwork": 8, "throughput": 32}[args.flow]
                    floor = .9 * frames * 16 / 1024 * 1000 / (rtt + 2 * args.jitter)
                    for field in (["down", "up"] if kind == "both" else ["down" if kind == "download" else "up"]):
                        verdict(med(row[field]) >= floor, f"{rtt} ms {field} median >= {floor:.3f} MiB/s")
    return rows


async def matrix(bench, args):
    await bench.ready("http")
    link = bench.link("http")

    def set_delay(one_way):
        link.delay["up"] = link.delay["down"] = one_way

    rows = await run_matrix(bench, link, args, set_delay, args.tag)
    verdict(all(not s.broken for s in link.scan.values()), "frame headers parsed throughout")
    verdict(link.proc.returncode is None and bench.remote.links[bench.ports["http"]] == [link], "same tunnel throughout")
    log("RESULT matrix " + json.dumps([dict(rtt=r["rtt"], n=r["n"], kind=r["kind"], med=r["median"], min=r["min"], max=r["max"])
                                       for r in rows]))


# ------------------------------------------------------------ dynamic network
async def watch(bench, link, flows, seconds, label, every=5.0, settle=None):
    """Verified throughput, peak in-flight frames and heartbeat round trips for a phase.
    With settle, also measure every stream from that many seconds into the phase."""
    begin = monotonic()
    d0, u0 = map(sum, flows.counts())
    t0, total_d, total_u = begin, 0, 0
    tail_d = tail_u = tail_seconds = 0
    samples = {"down_kib": [], "up_kib": []}
    link.peak = dict(up=0, down=0)
    peaks = dict(up=0, down=0)
    why = mark = None
    while True:
        await asyncio.sleep(.25)
        now = monotonic()
        why = loss(bench, link, flows.port) or flows.problem()
        if settle and not mark and now - begin >= settle:
            mark = now, flows.counts()
        if why or now - t0 >= every or now - begin >= seconds:
            d1, u1 = map(sum, flows.counts())
            dt = max(now - t0, 1e-6)
            beats = link.heartbeat_delays()
            waiting = [round(now - b["p"], 1) for b in link.beats if "ad" not in b]
            log(f"  [{label}] +{now - begin:5.1f}s down {(d1 - d0) / dt / 1024:9.1f} up {(u1 - u0) / dt / 1024:9.1f} KiB/s; "
                f"in-flight peak app->helper {link.peak['up']:3d} helper->app {link.peak['down']:3d}; "
                f"heartbeats {beats[-2:]} unanswered-for {waiting[-1:]}")
            if dt >= every * .95:
                samples["down_kib"].append(round((d1 - d0) / dt / 1024, 1))
                samples["up_kib"].append(round((u1 - u0) / dt / 1024, 1))
            total_d += d1 - d0
            total_u += u1 - u0
            # Do not count a pre-fault burst as learning the new route.
            if t0 - begin >= seconds / 2:
                tail_seconds += dt
                tail_d += d1 - d0
                tail_u += u1 - u0
            for key in peaks:
                peaks[key] = max(peaks[key], link.peak[key])
            link.peak = dict(up=0, down=0)
            d0, u0, t0 = d1, u1, now
        if why or now - begin >= seconds:
            break
    elapsed = monotonic() - begin
    result = dict(label=label, seconds=round(elapsed, 1), down_kib=round(total_d / elapsed / 1024, 1),
                  up_kib=round(total_u / elapsed / 1024, 1), peak=peaks, lost=why,
                  tail_seconds=round(tail_seconds, 2), samples=samples,
                  tail_down_kib=round(tail_d / tail_seconds / 1024, 1) if tail_seconds else 0,
                  tail_up_kib=round(tail_u / tail_seconds / 1024, 1) if tail_seconds else 0)
    if mark and now > mark[0]:
        moved = [[b - a for a, b in zip(*pair)] for pair in zip(mark[1], flows.counts())]
        down, up = (round(sum(values) / (now - mark[0]) / 1024, 1) for values in moved)
        result["settled"] = dict(down_kib=down, up_kib=up, min_stream_bytes=min(map(min, moved)))
    return result


async def connect_probe(bench, port, tag, out, timeout=90):
    start = monotonic()
    try:
        reader, writer = await asyncio.wait_for(va.open_through("http", port, "echo.test"), timeout)
    except Exception as error:      # noqa: BLE001
        out.append((tag, None, None, repr(error)[:60]))
        return
    shake = monotonic() - start
    try:
        ok = await xa.token_echo(reader, writer, 1024, timeout)
        out.append((tag, round(shake, 2), round(monotonic() - start - shake, 2), "ok" if ok else "MISMATCH"))
    except Exception as error:      # noqa: BLE001
        out.append((tag, round(shake, 2), None, repr(error)[:60]))
    finally:
        writer.close()


async def grid(bench, args):
    """Independent faults on up to three profiles in a single app."""
    async with asyncio.TaskGroup() as jobs:
        for rtt in args.rtts:
            opts = argparse.Namespace(**(vars(args) | {"rtt": rtt}))
            jobs.create_task(dyn(bench, opts, f"rtt{rtt}"))


async def dyn(bench, args, name="http"):
    port = bench.ports[name]
    await bench.ready(name)
    link = bench.link(name)
    base = args.rtt / 2000
    link.delay["up"] = link.delay["down"] = base
    down_n = args.streams if args.kind == "download" else 0 if args.kind == "upload" else args.streams // 2
    up_n = args.streams - down_n
    flows = Flows(bench, name)
    probes, probe_tasks, phases = [], [], []
    dirs = ("up", "down") if args.dirs == "both" else (args.dirs,)
    # The Windows plan runs this profile in place of network_app.py dyn --rtt 200 --kind both --rate 8192
    # --limit-in-flight. Keep that script's tighter limits for it.
    strict = ((args.case, args.flow, args.kind, args.dirs, args.rtt, args.rate, args.streams)
              == ("drop", "stable", "both", "both", 200, 8192, 8) and args.pre >= 10 and args.post >= 15)
    settle = 5 if strict else None
    finished = {}
    try:
        await flows.start(down_n, up_n)
        counts = dict(link.dsent)
        payload = dict(link.bytes_sent)
        pre = await watch(bench, link, flows, args.pre, name + " before", settle=settle)
        va.require(not pre["lost"], f"{name} did not reach the fault: {pre['lost']}")
        phases.append(pre)
        t_fault = monotonic()
        if args.case == "drop":
            carrying = [d for d, n in (("up", down_n), ("down", up_n)) if n and d in dirs]
            # A timeout is an invalid setup, never a successful fault.
            va.require(carrying, "Select a direction carrying bulk data")
            cap = FLOW[args.flow]
            minimum = args.min_peak or cap
            means = {d: (link.bytes_sent[d] - payload[d]) // max(1, link.dsent[d] - counts[d])
                     for d in carrying}
            va.require(all(pre["peak"][d] >= minimum for d in carrying),
                       f"{name} never filled {minimum} frames before the drop: {pre['peak']}")
            want = {d: max(minimum if len(carrying) == 1 else 0, (9 * pre["peak"][d] + 9) // 10)
                    for d in carrying}
            floors = {d: round(pre["peak"][d] * max(4096, .9 * means[d])) for d in carrying}
            log(f"ARM {name} mean bytes {means}, required frames {want} and bytes {floors}")
            link.arm(dirs, args.rate, want, floors)
            await asyncio.wait_for(link.fault.wait(), 8 if strict else 12)
            t_fault = link.fault_at
            log(f"FAULT {name} rate limit {args.rate} B/s on {dirs}, window before {pre['peak']}, "
                f"in flight at the fault (frames, bytes) {link.at_fault}, peak bytes {link.peak_bytes}")
        elif args.case == "lat":
            for d in dirs:
                link.delay[d] = args.fault_delay / 1000
            log(f"FAULT one-way delay {args.fault_delay} ms on {dirs}")
        elif args.case == "stall":
            for d in dirs:
                link.pause[d] = True
            log(f"FAULT transport stalled on {dirs} for {args.hold}s (no bytes lost)")
        if pre["lost"] is None:
            x_before = dict(link.xseen)
            got_before = flows.counts()

            async def later(delay, tag):
                await asyncio.sleep(delay)
                await connect_probe(bench, port, tag, probes, timeout=150)
                finished[tag] = monotonic()

            if strict:
                probe_tasks.append(asyncio.create_task(later(0, "during+0s")))
            probe_tasks.append(asyncio.create_task(later(3, "during+3s")))
            if args.hold >= 60:
                probe_tasks.append(asyncio.create_task(later(30, "during+30s")))
            hold = await watch(bench, link, flows, args.hold, name + " fault")
            held_for = monotonic() - t_fault
            got_after = flows.counts()
            progress = [b - a for part0, part1 in zip(got_before, got_after) for a, b in zip(part0, part1)]
            hold["streams_without_progress"] = sum(1 for v in progress if v <= 0)
            hold["min_stream_bytes"] = min(progress) if progress else None
            hold["wire_rate"] = {d: round(link.limited_bytes[d] / held_for) for d in dirs}
            hold["x_frames"] = {d: link.xseen[d] - x_before[d] for d in ("up", "down")}
            phases.append(hold)
            for d in ("up", "down"):
                link.rate[d] = None
                link.pause[d] = False
                link.delay[d] = base
            if hold["lost"] is None:
                log("FAULT cleared")
                probe_tasks.append(asyncio.create_task(connect_probe(bench, port, "after", probes)))
                phases.append(await watch(bench, link, flows, args.post, name + " after", settle=settle))
        lost = next((p["lost"] for p in phases if p["lost"]), None)
        lost_at = round(monotonic() - t_fault, 1) if lost else None
        with suppress(Exception):
            await asyncio.wait_for(asyncio.gather(*probe_tasks), 5 if lost else 95)
        beats = link.heartbeat_delays()
        timed = [(round(b["p"] - t_fault, 1), round(b["ad"] - b["p"], 2)) for b in link.beats if "ad" in b and b["p"] >= t_fault - 12]
        open_beats = [round(monotonic() - b["p"], 1) for b in link.beats if "ad" not in b]
        result = dict(tag=args.tag, case=args.case, kind=args.kind, streams=args.streams, rtt=args.rtt, dirs=args.dirs,
                      rate=args.rate if args.case == "drop" else None,
                      fault_delay=args.fault_delay if args.case == "lat" else None, hold=args.hold,
                      phases=phases, lost=lost, lost_after_fault_s=lost_at,
                      heartbeat_max=max(beats) if beats else None, heartbeats=beats[-12:], probes=probes,
                      flow_control=args.flow, at_fault=link.at_fault, highest=link.highest,
                      beats_since_fault=timed, unanswered=open_beats,
                      fault_rt_max=max([rt for at, rt in timed if at >= -11] or [None], key=lambda v: v or 0),
                      frames_up={k.decode(): v for k, v in link.frames["up"].items()},
                      frames_down={k.decode(): v for k, v in link.frames["down"].items()})
        log("RESULT dyn " + json.dumps(result))
        if lost:
            await asyncio.sleep(2)
            bench.show_logs(10)
        verdict(lost is None, f"dyn/{args.case} {args.kind} n={args.streams} "
                              f"{'rate=' + str(args.rate) if args.case == 'drop' else ''}: "
                              + (f"LOST after {lost_at}s: {lost}" if lost else "tunnel and every stream survived"))
        if lost is None and len(phases) == 3:
            for direction, n, field in (("up", down_n, "down_kib"), ("down", up_n, "up_kib")):
                if not n:
                    continue
                before, after = pre[field], phases[2][field]
                verdict(before > 0 and after >= .5 * before,
                        f"{name} {field} recovered independently: {before:.0f} -> {after:.0f} KiB/s")
                if args.case == "drop" and direction in dirs and args.rate >= 128 * 1024:
                    # Detect a one-way collapse hidden by good aggregate throughput.
                    # Allow at most one slow five-second bin after initial settling.
                    floor = .5 * min(before, args.rate / 1024)
                    values = hold["samples"][field][2:]
                    worst_pair = min((max(a, b) for a, b in zip(values, values[1:])), default=0)
                    verdict(hold[field] >= floor and worst_pair >= floor,
                            f"{name} {field} sustained during throttle: mean={hold[field]}, "
                            f"worst pair max={worst_pair}, minimum={floor:.1f} KiB/s")
            verdict(all(p[3] == "ok" for p in probes) and len(probes) == len(probe_tasks),
                    f"{name} new connections during/after the fault: {probes}")
            verdict(same_tunnel(bench, link), f"{name} same original tunnel through recovery")
            if args.case == "drop":
                verdict(hold["streams_without_progress"] == 0, f"every stream progressed during the limit (min {hold['min_stream_bytes']} bytes)")
                verdict(all(0 < r <= args.rate * 1.05 + 4096 / held_for for r in hold["wire_rate"].values()),
                        f"{name} delivered rate within the limit: {hold['wire_rate']}")
                during = [rt for at, rt in timed if at >= 0 and at + rt <= held_for]
                verdict(bool(during) and max(during) < 50, f"{name} heartbeat replies during drop: {during}")
            if strict:
                first, final = pre["settled"], phases[2]["settled"]
                verdict(min(first["min_stream_bytes"], final["min_stream_bytes"]) > 0,
                        f"{name} every stream also progressed before and after the limit: {first} -> {final}")
                verdict(all(final[key] >= .5 * first[key] for key in ("down_kib", "up_kib")),
                        f"{name} recovered half of the settled throughput in each direction")
                good = {tag: (shake, echo) for tag, shake, echo, state in probes if state == "ok"}
                after = sum(good.get("after", (99, 0)))
                late = {tag: round(at - t_fault - held_for, 1) for tag, at in finished.items()}
                verdict(after <= 15 and len(late) == 3 and max(late.values()) <= after + 15
                        and all(echo <= 90 for _, echo in good.values()),
                        f"{name} new connections finished in time: {after:.1f}s after the limit, "
                        f"earlier requests at {late} seconds from its end")
                verdict(name in (bench.resume() or ()), f"{name} kept for restart")
            if args.case == "lat" and args.flow == "throughput" and args.fault_delay >= 150:
                rtt_ms = args.fault_delay * len(dirs) + args.rtt * (2 - len(dirs)) / 2 + 2 * args.jitter
                floor = .9 * 32 * 16 * 1000 / rtt_ms
                for d, n, key in (("up", down_n, "tail_down_kib"), ("down", up_n, "tail_up_kib")):
                    if n:
                        verdict(hold["peak"][d] >= 32 and hold[key] >= floor,
                                f"{name} learned new route in {d}: {hold[key]} KiB/s for "
                                f"{hold['tail_seconds']}s, minimum {floor:.1f} KiB/s")
    finally:
        for task in probe_tasks:
            task.cancel()
        await asyncio.gather(*probe_tasks, return_exceptions=True)
        await flows.stop()


async def idle(bench, args):
    """A grown window, more than 2 s of silence, then every producer resumes at once."""
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    one_way = args.rtt / 2000
    link.delay["up"] = link.delay["down"] = one_way
    flows = Flows(bench)
    rows = []
    try:
        await flows.start(args.streams, args.streams)
        grown = await watch(bench, link, flows, args.pre, "grow")
        for pause in args.pauses:
            flows.gate.clear()
            quiet_since = None
            deadline = monotonic() + 30
            marks = (link.dsent["up"], link.dsent["down"])
            while monotonic() < deadline:
                await asyncio.sleep(.05)
                now_marks = (link.dsent["up"], link.dsent["down"])
                if now_marks != marks or link.flight("up") or link.flight("down"):
                    marks, quiet_since = now_marks, None
                elif quiet_since is None:
                    quiet_since = monotonic()
                elif monotonic() - quiet_since >= pause:
                    break
            silent = monotonic() - quiet_since if quiet_since else None
            base = (link.dsent["up"], link.dsent["down"])
            ack = (link.gseen["up"], link.gseen["down"])
            flows.gate.set()
            # Nothing can be acknowledged before one round trip has elapsed.
            first = None
            start = monotonic()
            while monotonic() - start < max(args.rtt / 1000 * .85, .05):
                await asyncio.sleep(.005)
                if first is None and (link.gseen["up"], link.gseen["down"]) != ack:
                    first = monotonic() - start
            burst = (link.dsent["up"] - base[0], link.dsent["down"] - base[1])
            acked = (link.gseen["up"] - ack[0], link.gseen["down"] - ack[1])
            rows.append(dict(pause=pause, silent=silent and round(silent, 2), burst_app=burst[0], burst_helper=burst[1],
                             acked_before_sample=acked, first_ack_s=first and round(first, 3)))
            log(f"  resume after {silent and round(silent, 2)}s of silence: frames sent before any G could return: "
                f"app {burst[0]} helper {burst[1]} (acks seen meanwhile {acked})")
            await asyncio.sleep(4)          # grow again
            why = loss(bench, link, port) or flows.problem()
            va.require(not why, f"idle: {why}")
        log("RESULT idle " + json.dumps(dict(tag=args.tag, rtt=args.rtt, streams=args.streams, grown=grown["peak"], rows=rows)))
        long = [r for r in rows if r["pause"] > 2]
        verdict(bool(long) and all(r["silent"] and r["silent"] > 2 for r in long), "verified idle intervals")
        verdict(grown["peak"]["up"] >= 32 and grown["peak"]["down"] >= 32, f"both windows grew first: {grown['peak']}")
        verdict(all(r["burst_app"] <= 8 for r in long), f"app side restarts with <= 8 frames after > 2 s idle: {[r['burst_app'] for r in long]}")
        verdict(all(r["burst_helper"] <= 8 for r in long), f"helper side restarts with <= 8 frames: {[r['burst_helper'] for r in long]}")
    finally:
        await flows.stop()


# ---------------------------------------------------------------- replacement
async def swap_round(bench, link, total, swap, mode, delay):
    port = bench.ports["http"]
    before = len(link.events)
    keep = [await va.open_through("http", port, "hold.test") for _ in range(total - swap)]
    old = [await va.open_through("http", port, "echo.test") for _ in range(swap)]
    original = link.ids("down", b"O", before)
    offset = len(link.events)
    r_before = (link.frames["up"].get(b"R", 0), link.frames["down"].get(b"R", 0))
    new = []

    async def reopen(reader, writer):
        if mode == "client":            # the remote application simply closes its socket
            writer.close()
        elif mode == "half":            # request FIN, read the rest, then close
            writer.write_eof()
            await asyncio.wait_for(reader.read(), 10)
            writer.close()
        else:                           # abortive close
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
            writer.transport.abort()
        began = monotonic()
        try:
            pair = await asyncio.wait_for(va.open_through("http", port, "echo.test"), 12)
        except Exception as error:      # noqa: BLE001
            return "refused", round(monotonic() - began, 2), type(error).__name__
        new.append(pair)
        try:
            ok = await xa.token_echo(*pair, 256, 12)
        except Exception as error:      # noqa: BLE001
            return "dead", round(monotonic() - began, 2), type(error).__name__
        return ("ok" if ok else "corrupt"), round(monotonic() - began, 2), None

    try:
        results = await asyncio.gather(*(reopen(*pair) for pair in old))
        await asyncio.sleep(.5 + 2 * delay)
        opened = link.ids("down", b"O", offset)
        rust_x = link.ids("up", b"X", offset)
        helper_x = link.ids("down", b"X", offset)
        fin_up = set(link.ids("up", b"F", offset))
        fin_down = set(link.ids("down", b"F", offset))
        both_fin = len([sid for sid in original[-swap:] if sid in fin_up and sid in fin_down])
        outcome = {}
        for kind, _, _ in results:
            outcome[kind] = outcome.get(kind, 0) + 1
        waits = sorted(r[1] for r in results)
        row = dict(open=total, replaced=swap, mode=mode, originals=len(original), double_fin=both_fin,
                   requested=swap, o_frames=len(opened), rust_x=len(rust_x), rust_x_on_new=len([s for s in rust_x if s in opened]),
                   helper_x=len(helper_x), resets_up=link.frames["up"].get(b"R", 0) - r_before[0],
                   resets_down=link.frames["down"].get(b"R", 0) - r_before[1],
                   outcome=outcome, wait_median=waits[len(waits) // 2], wait_max=waits[-1],
                   errors=sorted({r[2] for r in results if r[2]}))
        log("RESULT swap " + json.dumps(row))
        return row
    finally:
        for _, writer in keep + new:
            writer.close()
        await asyncio.sleep(1.5 + 2 * delay)


async def swap(bench, args):
    await bench.ready("http")
    link = bench.link("http")
    delay = args.delay / 1000
    link.delay["up"] = link.delay["down"] = delay
    cells = [(64, 4), (64, 8), (64, 16), (64, 32), (64, 64), (48, 16), (48, 32), (32, 32), (16, 16)]
    rows = []
    for total, k in cells:
        for _ in range(args.rounds):
            rows.append(await swap_round(bench, link, total, k, args.mode, delay))
    bad = [(r["open"], r["replaced"], r["outcome"]) for r in rows if r["outcome"].get("ok", 0) != r["replaced"]]
    verdict(not bad, f"swap mode={args.mode} delay={args.delay}ms: every replacement admitted and verified" + (f"; failures {bad}" if bad else ""))
    verdict(all(r["rust_x_on_new"] == 0 for r in rows), "no X from the app on a new stream")
    verdict(link.proc.returncode is None and bench.remote.links[bench.ports['http']] == [link], "tunnel stayed up")


# --------------------------------------------------------------------- memory
async def mem(bench, args):
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    state = bench.states["http"]
    state.setdefault("gate", asyncio.Event()).set()
    ps = procs(bench, link)
    await asyncio.sleep(2)
    rows = [("idle", shape(ps))]
    held = []
    try:
        if args.dir in ("down", "both"):
            # 'download' as seen from the remote side: targets blast, remote clients never read.
            for i in range(args.streams):
                held.append(await va.open_through("http", port, f"gate{9000 + i}.test"))
            await asyncio.sleep(args.hold)
            rows.append((f"{args.streams} downloads, remote readers stalled", shape(ps)))
            for _, writer in held:
                writer.transport.abort()
            held.clear()
            await asyncio.sleep(6)
            rows.append(("released", shape(ps)))
        if args.dir in ("up", "both"):
            # remote clients upload into local targets that never read. Raw sockets, as in block():
            # an asyncio transport.abort() calls shutdown() before close(), which did not free the slots.
            loop_ = asyncio.get_running_loop()
            offset = len(link.events)
            socks, pushers = [], []

            async def flood(sock):
                blob = os.urandom(65536)
                while True:
                    await loop_.sock_sendall(sock, blob)

            for i in range(args.streams):
                socks.append(await raw_connect(port, "stall.test", sndbuf=65536))
            pushers = [asyncio.create_task(flood(s)) for s in socks]
            ids = set(link.ids("down", b"O", offset))
            await asyncio.sleep(args.hold)
            rows.append((f"{args.streams} uploads, local targets stalled", shape(ps)))
            log(f"NOTE {len(ids)} upload streams; D frames awaiting W: {sum(link.await_w['down'].get(s, 0) for s in ids)}")
            for task in pushers:
                task.cancel()
            await asyncio.gather(*pushers, return_exceptions=True)
            for sock in socks:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
                sock.close()
            await asyncio.sleep(6)
            log(f"NOTE 6 s after the resets: X from helper {len(ids & set(link.ids('down', b'X', offset)))}, "
                f"X from app {len(ids & set(link.ids('up', b'X', offset)))} of {len(ids)}")
            rows.append(("released", shape(ps)))
        stats = dict(rounds=0, bytes=0)
        await va.echo_round("http", port, 1 << 20, stats)
        for label, values in rows:
            log(f"  {label:45s} (RSS MiB, threads, handles) {values}")
        log("RESULT mem " + json.dumps(dict(tag=args.tag, streams=args.streams, rows=rows)))
        verdict(link.proc.returncode is None and bench.remote.links[port] == [link], "tunnel survived the stalled peers; 1 MiB echo verified afterwards")
    finally:
        for _, writer in held:
            with suppress(Exception):
                writer.transport.abort()


# ------------------------------------------- stalled local targets, then reset
async def stuck(bench, args):
    """N uploads into local targets that never read; remote clients then go away; is the tunnel usable?"""
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    held, pushers = [], []

    async def push(writer):
        block = os.urandom(65536)
        while True:
            writer.write(block)
            await writer.drain()

    out = []
    await connect_probe(bench, port, "before", out, timeout=20)
    for i in range(args.streams):
        pair = await va.open_through("http", port, "stall.test")
        held.append(pair)
        pushers.append(asyncio.create_task(push(pair[1])))
    await asyncio.sleep(args.hold)
    ps = procs(bench, link)
    log(f"  {args.streams} uploads stalled: shape {shape(ps)}")
    await connect_probe(bench, port, "while-stalled", out, timeout=20)
    before = {d: dict(link.frames[d]) for d in ("up", "down")}
    for task in pushers:
        task.cancel()
    for _, writer in held:
        if args.mode == "rst":
            writer.transport.abort()
        else:
            writer.close()
    await asyncio.gather(*pushers, return_exceptions=True)
    start = monotonic()
    for at in (1, 6, 15, 30, 60, 90):
        if at > args.watch:
            break
        await asyncio.sleep(max(0, at - (monotonic() - start)))
        await connect_probe(bench, port, f"+{at}s", out, timeout=20)
        delta = {d: {k.decode(): v - before[d].get(k, 0) for k, v in link.frames[d].items() if v - before[d].get(k, 0)}
                 for d in ("up", "down")}
        alive = link.proc.returncode is None and bench.remote.links[port] == [link]
        log(f"  probe {out[-1]} frames since release {delta} same-tunnel={alive} shape {shape(ps)}")
        if not alive:
            break
    log("RESULT stuck " + json.dumps(dict(tag=args.tag, streams=args.streams, mode=args.mode, probes=out)))
    verdict(all(row[3] == "ok" for row in out if row[0].startswith("+")),
            f"stuck n={args.streams} mode={args.mode}: new connections work after the clients left: {out}")


# --------------------------------------------------- restart-time resume files
async def resumecases(bench, args):
    port = bench.ports["http"]
    config = bench.config
    files = {name: config / name for name in ("resume.json", "resume-targets.json", "profiles.json")}

    def read(name):
        try:
            return files[name].read_text(encoding="utf-8")
        except OSError:
            return None

    async def launch(label, expect, wait=12.0, sentinel=None):
        before = dict(conn=bench.remote.connections, auth=bench.remote.auth_attempts,
                      starts=len(bench.remote.starts[port]), stamp=bench.stamp("http"))
        bench.new_logs()
        T_APP[0] = monotonic()
        bench.start_app()
        begin = monotonic()
        restored = False
        hits = 0
        while monotonic() - begin < wait:
            await asyncio.sleep(.1)
            if sentinel is not None:
                sentinel.setblocking(False)
                with suppress(BlockingIOError, OSError):
                    peer, _ = sentinel.accept()
                    peer.close()
                    hits += 1
            if bench.stamp("http") > before["stamp"]:
                restored = True
                break
        took = monotonic() - begin
        if restored:
            await asyncio.sleep(.5)
        logs = [m for level, _, m in bench.new_logs() if level in ("WARN", "ERROR")]
        attempts = bench.remote.connections - before["conn"] + hits
        row = dict(case=label, expect=expect, restored=restored, seconds=round(took, 1), ssh_connections=attempts,
                   auth_attempts=bench.remote.auth_attempts - before["auth"],
                   helper_starts=len(bench.remote.starts[port]) - before["starts"],
                   resume=read("resume.json"), targets=(read("resume-targets.json") or "")[:90], warn=[m[:70] for m in logs[:3]])
        bench.stop_app()
        await asyncio.sleep(1.2)
        log("RESULT resume " + json.dumps(row, ensure_ascii=False))
        if expect == "restore":
            verdict(restored, f"{label}: restored")
        elif expect == "skip":
            verdict(not restored and attempts == 0 and row["helper_starts"] == 0,
                    f"{label}: not restored, no SSH connection attempted (connections {attempts})")
        return row

    # 1. Upgrade from 0.1.4: resume.json with IDs only.
    files["resume-targets.json"].unlink(missing_ok=True)
    await launch("legacy ids only (upgrade)", "restore")
    good = {name: read(name) for name in files}
    va.require(good["resume-targets.json"], "no resume-targets.json after the first restore")
    profile = json.loads(good["profiles.json"])[0]

    def put(resume=good["resume.json"], targets=good["resume-targets.json"], **change):
        entry = dict(profile)
        entry.update(change)
        files["profiles.json"].write_text(json.dumps([entry]), encoding="utf-8")
        files["resume.json"].write_text(resume, encoding="utf-8")
        if targets is None:
            files["resume-targets.json"].unlink(missing_ok=True)
        else:
            files["resume-targets.json"].write_text(targets, encoding="utf-8")

    put()
    await launch("unchanged files", "restore")
    with loop.listen(0) as spare:
        other = spare.getsockname()[1]
        spare.listen(8)
        put(sshPort=other)
        await launch("sshPort edited while stopped", "skip", sentinel=spare)
    with loop.listen(0) as spare:
        put(remoteProxyPort=spare.getsockname()[1])
    await launch("remoteProxyPort edited", "skip")
    put(sshUser="someone-else")
    await launch("sshUser edited", "skip")
    put(sshHost="127.0.0.2")
    await launch("sshHost edited (IPv4 loopback only)", "skip")
    put(privateKeyPath="other-key")
    await launch("privateKeyPath edited", "skip")
    put(authMethod="agent")
    await launch("authMethod edited (key -> agent)", "skip")
    put(tunnelMode="standard")
    await launch("tunnelMode edited (auto -> standard)", "skip")
    with loop.listen(0) as spare:
        put(localProxyPort=spare.getsockname()[1])
    await launch("localProxyPort edited", "skip")
    put(name="renamed only", connectTimeoutSeconds=7)
    await launch("only name/timeout edited", "restore")
    put(targets="{not json")
    await launch("resume-targets.json corrupt", "skip")
    put(targets="{}")
    await launch("resume-targets.json lacks the entry", "skip")
    put(targets=json.dumps({"http": "0" * 64}))
    await launch("resume-targets.json digest mismatch", "skip")
    put(targets=good["resume-targets.json"][: len(good["resume-targets.json"]) // 2])
    await launch("resume-targets.json truncated", "skip")
    put(resume='["http"', targets=good["resume-targets.json"])
    await launch("resume.json truncated", "skip")
    put(resume="[]", targets=good["resume-targets.json"])
    await launch("target present but id not enabled", "skip")
    # Documented limit: a legacy record is bound to whatever the profile says at first launch.
    put(targets=None, sshUser="someone-else")
    row = await launch("legacy ids + edited sshUser (documented limit)", "legacy", wait=10)
    log(f"NOTE legacy record with an edited target: {row['ssh_connections']} SSH connection(s), {row['auth_attempts']} auth attempt(s) were made")
    put()
    await launch("restored good files", "restore")
    previous = bench.stamp("http")
    bench.start_app()                       # main() expects a running app at the end
    await bench.ready("http", previous=previous, timeout=30)


# ----------------------------------------------------- slow remote start, etc.
async def slowstart(bench, args):
    port = bench.ports["http"]
    begin = bench.launched
    stamp = None
    with suppress(TimeoutError, RuntimeError):
        stamp = await bench.ready("http", timeout=args.watch)
    took = monotonic() - begin
    waited = monotonic() - bench.remote.connect_times[0] if stamp else 0
    starts = [round(t - begin, 2) for t in bench.remote.starts[port]]
    entries = bench.show_logs(14)
    warn = [m for level, _, m in entries if level in ("WARN", "ERROR")]
    usable = False
    if stamp:
        stats = dict(rounds=0, bytes=0)
        await va.echo_round("http", port, 1 << 17, stats)
        usable = True
    log("RESULT slowstart " + json.dumps(dict(
        tag=args.tag, start_delay=args.start_delay, repeat=args.repeat, auth_delay=args.auth_delay,
        ready_after=round(took, 2) if stamp else None, usable=usable, ssh_connections=bench.remote.connections,
        delayed_sessions=bench.remote.delayed, helper_starts=starts, warnings=len(warn), resume=bench.resume()), ensure_ascii=False))
    if args.start_delay and args.start_delay + 1 < (args.helper_timeout or 30):
        verdict(bench.remote.connections == 1, "first shell completed without reconnect")
    if (args.start_delay, args.helper_timeout, args.repeat, args.auth_delay, args.flow) == (35, 45, 1, 0, "stable"):
        # The Windows plan runs this setup in place of network_app.py slowstart. Keep that script's checks here.
        verdict(usable and waited >= 35 and took <= 55,
                f"ready {waited:.2f}s after the SSH connection, at least the 35s delay, and {took:.1f}s after launch")
        verdict(usable and same_tunnel(bench, bench.link("http")) and bench.resume() == ["http"],
                "original tunnel still open after the echo and kept for restart")
    verdict(usable, f"slowstart delay={args.start_delay}s x{args.repeat} auth_delay={args.auth_delay}s: "
                    + (f"ready after {took:.1f}s" if usable else f"NOT ready within {args.watch}s"))


async def slowstart_pre(bench, args):
    port = bench.ports["http"]
    if args.start_delay:
        bench.remote.script[port].extend([("delay", args.start_delay)] * args.repeat)
    bench.remote.auth_delay = args.auth_delay


async def notify(bench, args):
    """Consecutive helper failures: one warning per recovery cycle, again on a later cycle."""
    port = bench.ports["http"]
    stamp = await bench.ready("http")
    marker = "自动释放助手持续不可用"
    seen = []
    for cycle, failures in enumerate(args.cycles, 1):
        link = bench.link("http")
        bench.remote.script[port].extend(xa.HICCUPS["exit127"] * failures)
        before = bench.remote.failed
        starts0 = len(bench.remote.starts[port])
        bench.new_logs()
        begin = monotonic()
        link.conn.abort()
        stamp = await bench.ready("http", previous=stamp, timeout=args.watch)
        took = monotonic() - begin
        await asyncio.sleep(1)
        entries = bench.new_logs()
        hits = [m for level, pid, m in entries if marker in (m or "")]
        named = [pid for level, pid, m in entries if marker in (m or "")]
        starts = [round(t - begin, 1) for t in bench.remote.starts[port][starts0:]]
        seen.append(len(hits))
        log(f"RESULT notify cycle {cycle}: {failures} failures injected={bench.remote.failed - before}, recovered after {took:.1f}s, "
            f"helper starts at {starts}, warnings={len(hits)} profile={named} resume={bench.resume()}")
        want = 1 if failures >= 3 else 0
        # UI notifications need a WebView. A smoke app can verify recovery,
        # not whether a user saw the in-memory warning.
        verdict(bench.remote.failed - before == failures and bench.resume() == ["http"],
                f"cycle {cycle}: all {failures} faults injected and recovery record retained")
        log(f"NOTE persistent log matches={len(hits)}, expected UI warnings={want}, WebView not exercised")
        if hits:
            log(f"   text: {hits[0][:160]}")
    stats = dict(rounds=0, bytes=0)
    await va.echo_round("http", port, 1 << 17, stats)


# ------------------------------------------- what is accepted as a local proxy
def web_service(status, hits):
    """A plain web application: every request, CONNECT included, gets the same status."""
    reasons = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
               407: "Proxy Authentication Required", 501: "Not Implemented", 502: "Bad Gateway", 503: "Service Unavailable"}

    async def serve(reader, writer):
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                method, target = head.split(b" ", 2)[:2]
                hits.append((method.decode(), target.decode()[:40]))
                if method == b"GET" and target == b"/admin":
                    body = b"ROUTER-ADMIN-PAGE secret=42"
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                else:
                    body = b"<html>nope</html>"
                    writer.write(b"HTTP/1.1 %d %s\r\nContent-Type: text/html\r\nContent-Length: %d\r\n\r\n"
                                 % (status, reasons[status].encode(), len(body)) + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError):
            pass
        finally:
            writer.close()
    return serve


async def web_pre(bench, args):
    bench.hits = []
    bench.servers["http"].close()
    await bench.servers["http"].wait_closed()
    bench.servers["http"] = await asyncio.start_server(web_service(args.status, bench.hits), HOST, bench.proxy_ports["http"])
    if args.tunnel == "standard":
        bench.remote.allow_forward = True
        bench.write_profiles(http=dict(tunnelMode="standard"))


async def webprobe(bench, args):
    port = bench.ports["http"]
    stamp = None
    with suppress(TimeoutError, RuntimeError):
        stamp = await bench.ready("http", timeout=args.watch)
    exposed = None
    if stamp:
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(HOST, port), 5)
            writer.write(b"GET /admin HTTP/1.1\r\nHost: x\r\n\r\n")
            data = await asyncio.wait_for(reader.read(200), 8)
            exposed = b"ROUTER-ADMIN-PAGE" in data
            writer.close()
        except Exception as error:      # noqa: BLE001
            exposed = repr(error)[:60]
    bench.show_logs(6)
    verdict(not stamp and bench.remote.connections == 0 and bool(bench.hits),
            f"ordinary HTTP {args.status} was probed but opened no SSH connection")
    log("RESULT webprobe " + json.dumps(dict(tag=args.tag, tunnel=args.tunnel, status=args.status, shared=bool(stamp),
                                              admin_page_reachable_from_remote=exposed, requests_seen=bench.hits[:6],
                                              resume=bench.resume()), ensure_ascii=False))


# -------------------------------- standard forwarding vs helper, same TCP path
class Relay:
    """A TCP hop between ssh.exe and the SSH server with a one-way delay per direction."""

    CAP = 32 << 20

    def __init__(self, target):
        self.target = target
        self.delay = 0.0
        self.count = 0

    async def start(self):
        self.server = await asyncio.start_server(self.handle, HOST, 0, limit=1 << 20)
        self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, reader, writer):
        try:
            reader2, writer2 = await asyncio.open_connection(HOST, self.target, limit=1 << 20)
        except OSError:
            writer.close()
            return
        self.count += 1
        tasks = [asyncio.create_task(self.pump(reader, writer2)), asyncio.create_task(self.pump(reader2, writer))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            for w in (writer, writer2):
                with suppress(Exception):
                    w.transport.abort()

    async def pump(self, reader, writer):
        queue = asyncio.Queue()
        held = 0
        space = asyncio.Event()
        space.set()

        async def intake():
            nonlocal held
            try:
                while data := await reader.read(1 << 18):
                    held += len(data)
                    queue.put_nowait((monotonic(), data))
                    if held > self.CAP:
                        space.clear()
                        await space.wait()
            except (ConnectionError, OSError):
                pass
            finally:
                queue.put_nowait(None)

        feeder = asyncio.create_task(intake())
        try:
            while (item := await queue.get()) is not None:
                at, data = item
                wait = at + self.delay - monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                writer.write(data)
                await writer.drain()
                held -= len(data)
                if held <= self.CAP:
                    space.set()
        except (ConnectionError, OSError):
            pass
        finally:
            feeder.cancel()


async def std_pre(bench, args):
    bench.relay = Relay(bench.ssh_port)
    await bench.relay.start()
    bench.ssh_port = bench.relay.port
    if args.tunnel == "standard":
        bench.remote.allow_forward = True
        bench.write_profiles(http=dict(tunnelMode="standard"))
    else:
        bench.write_profiles()


async def std(bench, args):
    await bench.ready("http")
    link = bench.link("http") if args.tunnel != "standard" else None

    def set_delay(one_way):
        bench.relay.delay = one_way

    rows = await run_matrix(bench, link, args, set_delay, f"{args.tag}/{args.tunnel}")
    verdict(bench.relay.count == 1, f"one SSH connection through the delay hop ({bench.relay.count})")
    log(f"RESULT std {args.tunnel} " + json.dumps([dict(rtt=r["rtt"], n=r["n"], kind=r["kind"], med=r["median"], min=r["min"], max=r["max"])
                                                     for r in rows]))


# ------------------------------------------------------------------------ main

# ============================================================ additional scenarios
async def raw_connect(port, name, rcvbuf=None, sndbuf=None):
    """A plain non-blocking client socket through the tunnel, so that reads and writes are paced by this test."""
    loop_ = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    if rcvbuf:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    if sndbuf:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, sndbuf)
    try:
        await asyncio.wait_for(loop_.sock_connect(sock, (HOST, port)), 10)
        await loop_.sock_sendall(sock, f"CONNECT {name}:1 HTTP/1.1\r\n\r\n".encode())
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            data = await asyncio.wait_for(loop_.sock_recv(sock, 1), 20)
            va.require(data and len(head) < 1024, "CONNECT failed")
            head += data
        va.require(head.startswith(b"HTTP/1.1 200"), f"bad CONNECT reply {head[:40]!r}")
    except BaseException:
        sock.close()
        raise
    return sock


def gen_digest(seed, size):
    rng, digest = random.Random(seed), hashlib.sha256()
    while size:
        chunk = rng.randbytes(min(size, 65536))
        digest.update(chunk)
        size -= len(chunk)
    return digest.digest()


def same_tunnel(bench, link):
    return link.proc.returncode is None and not link.conn.is_closed() and bench.remote.links[link.port] == [link]


def receive_progress(sock):
    """Observe only this fixture socket. No system-wide counters are enabled."""
    import ctypes

    # SIO_TCP_INFO v0 from mstcpip.h. BytesIn is the receiver's TCP count,
    # not a measurement of exactly when the peer processed each TCP ACK.
    version = ctypes.c_uint32()
    actual = ctypes.c_uint32()
    info = ctypes.create_string_buffer(128)
    handle = ctypes.c_size_t(sock.fileno())
    api = ctypes.windll.ws2_32
    result = api.WSAIoctl(handle, ctypes.c_uint32(0xd8000027), ctypes.byref(version), 4, info,
                          len(info), ctypes.byref(actual), None, None)
    received = window = None
    if result == 0 and actual.value >= 64:
        received = struct.unpack_from("<Q", info, 56)[0]
        window = struct.unpack_from("<I", info, 40)[0]
    queued = ctypes.c_uint32()
    result = api.ioctlsocket(handle, ctypes.c_uint32(0x4004667f), ctypes.byref(queued))  # FIONREAD
    return received, window, queued.value if result == 0 else None


async def paced_read(sock, rate, digest, label=None):
    """Drain actual kernel bytes for 75 seconds, with no read-ahead transport."""
    event_loop = asyncio.get_running_loop()
    began = monotonic()
    count = 0
    samples = []
    try:
        while monotonic() - began < 75:
            limit = max(1, rate // 4)
            chunk = await asyncio.wait_for(event_loop.sock_recv(sock, limit), timeout=30)
            if not chunk:
                break
            digest.update(chunk)
            count += len(chunk)
            await asyncio.sleep(max(0, began + count / rate - monotonic()))
            elapsed = monotonic() - began
            if label and elapsed >= len(samples) + 1:
                samples.append((round(elapsed, 2), count, *receive_progress(sock)))
    finally:
        if label:
            log(f"TCP progress {label} [seconds, bytes read, TCP BytesIn, receive window, unread bytes] "
                f"{json.dumps(samples)}")
    if label:
        # On a successful run the receiver cannot account for its payload
        # using buffered data alone. Check progression in the timed section.
        verdict(len(samples) >= 70 and count >= rate * 70, f"{label}: sustained kernel reads, {count} bytes")
        ingress = [total + waiting for _, total, _, _, waiting in samples if waiting is not None]
        verdict(len(ingress) >= 2 and ingress[-1] > ingress[0],
                f"{label}: fresh TCP payload arrived after the initial receive buffer filled")
    return count


class RawProxy:
    """Read the request header without creating a Proactor read-ahead buffer."""

    def __init__(self, state):
        self.state = state
        self.loop = asyncio.get_running_loop()
        self.listener = loop.listen(0)
        self.listener.listen(64)
        self.listener.setblocking(False)
        self.port = self.listener.getsockname()[1]
        self.workers = set()
        self.acceptor = asyncio.create_task(self.accept())

    async def accept(self):
        while True:
            sock, _ = await self.loop.sock_accept(self.listener)
            sock.setblocking(False)
            task = asyncio.create_task(self.serve(sock))
            self.workers.add(task)
            task.add_done_callback(self.workers.discard)

    async def serve(self, sock):
        writer = None
        try:
            head = bytearray()
            async with asyncio.timeout(10):
                while not head.endswith(b"\r\n\r\n"):
                    byte = await self.loop.sock_recv(sock, 1)
                    if not byte or len(head) >= 1024:
                        return
                    head.extend(byte)
            if not head.startswith(b"CONNECT "):
                return
            name = head.split(b" ")[1].decode("ascii").rsplit(":", 1)[0]
            first = name.partition(".")[0]
            ok = b"HTTP/1.1 200 Connection established\r\n\r\n"
            if first.startswith("sip") and first[3:].isdigit():
                rate = int(first[3:])
                if not 256 <= rate <= 65536:
                    return
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                await self.loop.sock_sendall(sock, ok)
                digest = hashlib.sha256()
                await paced_read(sock, rate, digest, "upload 256 B/s" if rate == 256 else None)
                while data := await self.loop.sock_recv(sock, 65536):
                    digest.update(data)
                await self.loop.sock_sendall(sock, digest.digest() + va.TAIL)
                return
            reader, writer = await asyncio.open_connection(sock=sock)
            if name == HOST:
                await loop.verify_http_probe(reader, writer, bytes(head), self.state["app"])
                return
            writer.write(ok)
            await writer.drain()
            await va.behave(name, reader, writer, self.state)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except Exception as exc:
            verdict(False, f"raw receiver error {exc!r}")
        finally:
            if writer is None:
                sock.close()
            else:
                writer.close()

    def close(self):
        self.acceptor.cancel()
        for task in self.workers:
            task.cancel()
        self.listener.close()


async def pause(bench, args):
    """Legitimate back-pressure: paused and slow readers, half-close, idle. Exercise socket progress and the low-pressure timeout."""
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    loop_ = asyncio.get_running_loop()
    began = monotonic()

    def fail(error):
        return f"{type(error).__name__}: {error}"[:70] + f" at +{monotonic() - began:.0f}s"

    async def upload_hold(seconds, size=4 << 20):
        reader, writer = await va.open_through("http", port, f"hold{seconds}.test")
        try:
            body = random.Random(seconds).randbytes(size)
            writer.write(body)
            writer.write_eof()
            reply = await asyncio.wait_for(reader.read(), seconds + 60)
            return "ok" if reply == hashlib.sha256(body).digest() + va.TAIL else f"BROKEN reply of {len(reply)} bytes at +{monotonic() - began:.0f}s"
        except Exception as error:      # noqa: BLE001
            return fail(error)
        finally:
            writer.close()

    async def upload_sip(rate, size=1 << 20):
        reader, writer = await va.open_through("http", port, f"sip{rate}.test")
        try:
            body = random.Random(rate).randbytes(size)
            writer.write(body)
            writer.write_eof()
            reply = await asyncio.wait_for(reader.read(), 150)
            return "ok" if reply == hashlib.sha256(body).digest() + va.TAIL else f"BROKEN reply of {len(reply)} bytes at +{monotonic() - began:.0f}s"
        except Exception as error:      # noqa: BLE001
            return fail(error)
        finally:
            writer.close()

    async def download(seed, size, wait=0, sip=0, rcvbuf=32768):
        got, count = hashlib.sha256(), 0
        sock = await raw_connect(port, "gen.test", rcvbuf=rcvbuf)
        try:
            await loop_.sock_sendall(sock, struct.pack("!IQ", seed, size))
            sock.shutdown(socket.SHUT_WR)
            if wait:
                await asyncio.sleep(wait)
            if sip and not args.buffered_sip:
                count += await paced_read(sock, sip, got, f"download {sip} B/s")
            elif sip:
                end = monotonic() + 75
                while monotonic() < end:
                    data = await asyncio.wait_for(loop_.sock_recv(sock, max(64, sip // 4)), 60)
                    if not data:
                        break
                    got.update(data)
                    count += len(data)
                    await asyncio.sleep(.25)
            while True:
                data = await asyncio.wait_for(loop_.sock_recv(sock, 65536), 60)
                if not data:
                    break
                got.update(data)
                count += len(data)
            return "ok" if count == size and got.digest() == gen_digest(seed, size) else f"BROKEN after {count} of {size} bytes at +{monotonic() - began:.0f}s"
        except Exception as error:      # noqa: BLE001
            return fail(error) + f" after {count} bytes"
        finally:
            sock.close()

    async def idle(seconds):
        reader, writer = await va.open_through("http", port, "echo.test")
        try:
            first = await xa.token_echo(reader, writer, 256, 10)
            await asyncio.sleep(seconds)
            return "ok" if first and await xa.token_echo(reader, writer, 256, 10) else "BROKEN echo"
        except Exception as error:      # noqa: BLE001
            return fail(error)
        finally:
            writer.close()

    async def late_reply(seconds):
        reader, writer = await va.open_through("http", port, f"wait{seconds}.test")
        try:
            body = os.urandom(4096)
            writer.write(body)
            writer.write_eof()
            reply = await asyncio.wait_for(reader.read(), seconds + 30)
            return "ok" if reply == hashlib.sha256(body).digest() + va.TAIL else f"BROKEN reply of {len(reply)} bytes"
        except Exception as error:      # noqa: BLE001
            return fail(error)
        finally:
            writer.close()

    jobs = {
        "target stops reading 30 s, 4 MiB upload + FIN": upload_hold(30),
        "target stops reading 60 s, 4 MiB upload + FIN": upload_hold(60),
        "client stops reading 30 s, 4 MiB download": download(730, 4 << 20, wait=30),
        "client stops reading 60 s, 4 MiB download": download(760, 4 << 20, wait=60),
        "target reads 256 B/s for 75 s, 1 MiB upload": upload_sip(256),
        "client reads 1024 B/s for 75 s, 2 MiB download": download(701, 2 << 20, sip=1024, rcvbuf=4096),
        "client reads 256 B/s for 75 s, 2 MiB download": download(702, 2 << 20, sip=256, rcvbuf=4096),
        "idle 70 s between two echoes": idle(70),
        "request + FIN, reply after 60 s of silence": late_reply(60),
    }
    x0 = dict(link.xseen)
    values = await asyncio.gather(*jobs.values())
    out = dict(zip(jobs, values))
    for name, value in out.items():
        log(f"  {name:52s} {value}")
    stats = dict(rounds=0, bytes=0)
    await va.echo_round("http", port, 1 << 20, stats)
    log("RESULT pause " + json.dumps(dict(tag=args.tag, cases=out, x_from_app=link.xseen["up"] - x0["up"],
                                           x_from_helper=link.xseen["down"] - x0["down"], same_tunnel=same_tunnel(bench, link))))
    verdict(same_tunnel(bench, link), "tunnel unchanged; 1 MiB echo verified afterwards")
    for name in ("target stops reading 30 s, 4 MiB upload + FIN", "client stops reading 30 s, 4 MiB download",
                 "idle 70 s between two echoes", "request + FIN, reply after 60 s of silence",
                 "target reads 256 B/s for 75 s, 1 MiB upload", "client reads 1024 B/s for 75 s, 2 MiB download",
                 "client reads 256 B/s for 75 s, 2 MiB download"):
        verdict(out[name] == "ok", f"{name}: {out[name]}")
    for name in ("target stops reading 60 s, 4 MiB upload + FIN", "client stops reading 60 s, 4 MiB download"):
        log(f"NOTE low-pressure stall observation: {name}: {out[name]}")


async def block(bench, args):
    """64 blocked streams, the clients leave (or stay), every slot must come back; repeated to expose leaks."""
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    loop_ = asyncio.get_running_loop()
    n = args.streams
    flow = "down" if args.dir == "up" else "up"        # direction the blocked D frames travel
    ps = procs(bench, link)
    bench.states["http"].setdefault("gate", asyncio.Event()).set()
    keep_idle = n < 64
    want_fresh = 64 - (1 if keep_idle else 0)
    idle_pair = None
    if keep_idle:
        idle_pair = await va.open_through("http", port, "echo.test")
        va.require(await xa.token_echo(*idle_pair, 256, 10), "idle echo failed")
    rows = []

    async def flood(sock):
        blob = bytes(65536)
        while True:
            await loop_.sock_sendall(sock, blob)

    socks, pushers, child = [], [], None
    try:
        for round_no in range(1, args.rounds + 1):
            offset = len(link.events)
            row = dict(round=round_no, shape_before=shape(ps))
            socks, pushers, child = [], [], None
            if args.dir == "up" and args.mode == "kill":
                child = await asyncio.create_subprocess_exec(
                    sys.executable, "-I", "-B", str(Path(__file__).with_name("flood_child.py")),
                    str(port), str(n), str(link.proc.pid),
                    stdout=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL,
                    env=loop.isolated_env(bench.folder), cwd=bench.folder, creationflags=subprocess.CREATE_NO_WINDOW)
                line = await asyncio.wait_for(child.stdout.readline(), 40)
                va.require(line.strip() == b"CONNECTED", f"child said {line!r}")
            elif args.dir == "up":
                for _ in range(n):
                    socks.append(await raw_connect(port, "stall.test", sndbuf=65536))
                pushers = [asyncio.create_task(flood(s)) for s in socks]
            else:
                for i in range(n):
                    socks.append(await raw_connect(port, f"gate{9000 + round_no * 100 + i}.test", rcvbuf=32768))
            ids = set(link.ids("down", b"O", offset))
            va.require(len(ids) == n, f"expected {n} new streams, saw {len(ids)}")
            begin = changed = monotonic()
            last = None
            while True:
                await asyncio.sleep(.2)
                counts = [link.await_w[flow].get(s, 0) for s in ids]
                if counts != last:
                    changed, last = monotonic(), counts
                if monotonic() - changed >= 2 and min(counts) >= 4:
                    break
                va.require(monotonic() - begin < 40, f"streams never settled: total {sum(counts)}")
            row.update(blocked_after=round(monotonic() - begin, 1), awaiting_w_total=sum(counts),
                       awaiting_w_min=min(counts), awaiting_w_max=max(counts), shape_blocked=shape(ps))
            for task in pushers:
                task.cancel()
            await asyncio.gather(*pushers, return_exceptions=True)
            started = monotonic()
            if child is not None:
                blocked = await asyncio.wait_for(child.stdout.readline(), 12)
                va.require(blocked.strip() == b"BLOCKED", "client process never blocked")
                child.kill()                     # this test's own child process
                await child.wait()
            for sock in socks:
                if args.mode == "rst":
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
                    sock.close()
                elif args.mode == "half":
                    sock.shutdown(socket.SHUT_WR)
                elif args.mode in ("close", "client"):
                    sock.close()
            log(f"round {round_no}: {n} streams blocked ({args.dir}), awaiting W total {sum(counts)} "
                f"per stream {min(counts)}..{max(counts)}; clients now: {args.mode}")
            freed = None
            while monotonic() - started < args.watch:
                helper_x = set(link.ids("down", b"X", offset))
                app_x = set(link.ids("up", b"X", offset))
                done = set(link.ids("down", b"F", offset)) & set(link.ids("up", b"F", offset))
                if not ids - helper_x - app_x - done:
                    freed = round(monotonic() - started, 1)
                    break
                if not same_tunnel(bench, link):
                    break
                await asyncio.sleep(.25)
            row.update(freed_after=freed, x_from_helper=len(ids & set(link.ids("down", b"X", offset))),
                       x_from_app=len(ids & set(link.ids("up", b"X", offset))), same_tunnel=same_tunnel(bench, link))
            for sock in socks:
                sock.close()
            fresh, replies = [], []
            offset2 = len(link.events)
            try:
                for _ in range(want_fresh):
                    fresh.append(await asyncio.wait_for(va.open_through("http", port, "echo.test"), 8))
                replies = await asyncio.gather(*(xa.token_echo(*pair, 1024, 15) for pair in fresh), return_exceptions=True)
            except Exception as error:      # noqa: BLE001
                row["fresh_error"] = f"{type(error).__name__}: {error}"[:80]
            row.update(fresh_opened=len(fresh), fresh_verified=sum(1 for r in replies if r is True),
                       fresh_streams=len(set(link.ids("down", b"O", offset2))))
            if keep_idle:
                try:
                    row["idle_ok"] = await xa.token_echo(*idle_pair, 256, 10)
                except Exception as error:      # noqa: BLE001
                    row["idle_ok"] = f"{type(error).__name__}"
            for _, writer in fresh:
                writer.close()
            await asyncio.sleep(3)
            row["shape_after"] = shape(ps)
            rows.append(row)
            log("ROUND " + json.dumps(row))
            if not same_tunnel(bench, link):
                break
    finally:
        if child is not None and child.returncode is None:
            child.kill()
            await child.wait()
        for task in pushers:
            task.cancel()
        await asyncio.gather(*pushers, return_exceptions=True)
        for sock in socks:
            sock.close()
        if idle_pair:
            idle_pair[1].close()
    stats = dict(rounds=0, bytes=0)
    await va.echo_round("http", port, 1 << 20, stats)
    log("RESULT block " + json.dumps(dict(tag=args.tag, dir=args.dir, mode=args.mode, streams=n, rows=rows)))
    verdict(all(r["freed_after"] is not None for r in rows), f"block {args.dir}/{args.mode}: every blocked stream was reset; seconds per round {[r['freed_after'] for r in rows]}")
    verdict(all(r["fresh_verified"] == want_fresh and r["fresh_streams"] == want_fresh for r in rows), f"{want_fresh} simultaneous replacement streams carried verified data: {[(r['fresh_opened'], r['fresh_verified']) for r in rows]}")
    if keep_idle:
        verdict(all(r["idle_ok"] is True for r in rows), "the idle connection opened before the fault still echoes")
    else:
        log("NOTE 64 blocked streams use every slot, so no extra idle connection was held in this run")
    verdict(same_tunnel(bench, link), "same tunnel throughout")
    verdict(all(r["awaiting_w_total"] <= 4 * n + 256 and r["awaiting_w_max"] <= 64 for r in rows),
            f"credit budget respected: totals {[r['awaiting_w_total'] for r in rows]}")
    if len(rows) > 1:
        verdict(rows[-1]["awaiting_w_total"] >= rows[0]["awaiting_w_total"] - 8,
                f"no credit lost between rounds: {[r['awaiting_w_total'] for r in rows]}")


async def hog(bench, args):
    """Do a few slow readers keep the shared credit pool away from a fast stream?"""
    port = bench.ports["http"]
    await bench.ready("http")
    link = bench.link("http")
    loop_ = asyncio.get_running_loop()
    link.delay["up"] = link.delay["down"] = args.rtt / 2000
    rtt = args.rtt / 1000
    fast = Flows(bench)
    socks, tasks = [], []

    upload = args.kind == "upload"
    flow = "down" if upload else "up"                   # direction the D frames of this test travel

    def moved():
        return fast.counts()[1][0] if upload else fast.counts()[0][0]

    async def speed(seconds):
        a, t = moved(), monotonic()
        await asyncio.sleep(seconds)
        why = fast.problem() or loss(bench, link, port)
        va.require(not why, str(why))
        return round((moved() - a) / (monotonic() - t) / MIB, 3)

    async def flood(sock):
        blob = os.urandom(65536)
        while True:
            await loop_.sock_sendall(sock, blob)

    async def sip(sock):
        step = max(256, args.rate // 4)
        while True:
            data = await loop_.sock_recv(sock, step)
            if not data:
                return
            await asyncio.sleep(len(data) / args.rate)

    try:
        await fast.start(0 if upload else 1, 1 if upload else 0)
        await asyncio.sleep(max(3, 20 * rtt))
        link.peak = dict(up=0, down=0)
        alone = await speed(max(6, 15 * rtt))
        window_alone = link.peak[flow]
        offset = len(link.events)
        for i in range(args.streams):
            if upload:      # the local target reads args.rate B/s for 75 s; this client floods it
                socks.append(await raw_connect(port, f"sip{args.rate}.test", sndbuf=65536))
                tasks.append(asyncio.create_task(flood(socks[-1])))
            else:
                socks.append(await raw_connect(port, f"gate{8000 + i}.test", rcvbuf=8192))
                tasks.append(asyncio.create_task(sip(socks[-1])))
        slow_ids = set(link.ids("down", b"O", offset))
        await asyncio.sleep(max(8, 30 * rtt))
        link.peak = dict(up=0, down=0)
        crowded = await speed(max(8, 20 * rtt))
        held = sorted(link.await_w[flow].get(s, 0) for s in slow_ids)
        fast_held = [v for s, v in link.await_w[flow].items() if s not in slow_ids and v > 0]
        window_crowded = link.peak[flow]
        verdict(len(slow_ids) == args.streams and all(not t.done() for t in tasks)
                and min(held) > 0, "every slow stream remained active with outstanding writes")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for sock in socks:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
            sock.close()
        await asyncio.sleep(max(4, 20 * rtt))
        after = await speed(max(6, 15 * rtt))
        result = dict(tag=args.tag, kind="upload" if upload else "download", rtt=args.rtt, slow_streams=args.streams, slow_rate=args.rate, fast_alone=alone,
                      fast_with_slow=crowded, fast_after=after, ratio=round(crowded / alone, 3) if alone else None,
                      slow_awaiting_w=held, slow_total=sum(held), fast_awaiting_w=fast_held,
                      window_alone=window_alone, window_crowded=window_crowded, flow_control=args.flow)
        log("RESULT hog " + json.dumps(result))
        verdict(alone > 0 and after >= .8 * alone, "fast transfer recovers when slow peers leave")
        verdict(crowded >= .5 * alone, f"hog RTT {args.rtt} ms: a fast {'upload' if upload else 'download'} next to {args.streams} slow readers "
                                       f"({args.rate} B/s each): {alone} -> {crowded} -> {after} MiB/s")
        verdict(same_tunnel(bench, link), "same tunnel throughout")
    finally:
        for task in tasks:
            task.cancel()
        for sock in socks:
            sock.close()
        await asyncio.gather(*tasks, return_exceptions=True)
        await fast.stop()


async def park_direction(bench, link, args, kind):
    """Stop several previously fast receivers one at a time, then measure a fresh flow."""
    upload = kind == "upload"
    direction = "down" if upload else "up"
    threshold = {"throughput": 40, "stable": 16, "weakNetwork": 8}[args.flow]
    state = bench.states["http"]
    receivers = state["park"] = {}
    clients = []

    async def upload_bytes(index, sock):
        # Do not use a Proactor transport for the blocked upload client.
        # shutdown() in its abort path can turn an intended RST into a FIN.
        gen = random.Random(5000 + index)
        loop = asyncio.get_running_loop()
        while True:
            await loop.sock_sendall(sock, gen.randbytes(65536))

    def within_budget(debts):
        shared = sum(max(n - 4, 0) for n in debts)
        extra = sum(max(n - threshold, 0) for n in debts)
        return all(4 <= n <= 64 for n in debts) and shared <= 256 and extra <= 64 - threshold

    peers, paused, sids, rows = [], [], [], []
    link.delay["up"] = link.delay["down"] = args.rtt / 2000

    async def fresh_speed():
        sample = await measure(bench, link, kind, 1, 3, 6)
        return sample["up" if upload else "down"]

    def count(peer):
        return peer.counts()[int(upload)][0]

    alone = await fresh_speed()
    va.require(alone > 0, "no baseline payload")
    try:
        for i in range(args.streams):
            offset = len(link.events)
            peer = Flows(bench)
            peers.append(peer)
            link.peak[direction] = 0
            if upload:
                index = Flows.serial
                Flows.serial += 1
                client = await raw_connect(peer.port, f"sink{index}.test", sndbuf=65536)
                clients.append(client)
                peer.up_ids.append(index)
                peer.tasks.append(asyncio.create_task(upload_bytes(index, client)))
            else:
                await peer.start(1, 0)
            await asyncio.sleep(3)
            ids = link.ids("down", b"O", offset)
            va.require(len(ids) == 1 and count(peer) >= 256 * 1024 and not peer.problem(),
                       f"{kind} peer {i}: failed to establish a busy stream")
            sid = ids[0]
            sids.append(sid)
            transport = receivers[peer.up_ids[0]] if upload else peer.writers[0].transport
            transport.pause_reading()
            paused.append(transport)
            # Wait for the outstanding data to reach the blocked receiver.
            # G must drain while W stays outstanding, on the original stream.
            until = monotonic() + 12
            settled = None
            last = None
            while monotonic() < until:
                await asyncio.sleep(.1)
                debt = [link.await_w[direction][n] for n in sids]
                if link.flight(direction) == 0 and min(debt) >= 4 and debt == last:
                    settled = settled or monotonic()
                    if monotonic() - settled >= .6:
                        break
                else:
                    settled = None
                last = debt
            else:
                raise RuntimeError(f"park {kind}: G did not drain with W outstanding: {last}")
            va.require(not any(p.problem() for p in peers) and same_tunnel(bench, link), "parked peer was lost")
            row = dict(id=sid, verified=count(peer), peak=link.peak[direction], debt=debt)
            rows.append(row)
            log(f"PARK {kind} {row}")
            verdict(within_budget(debt),
                    f"{kind} bounded G-acknowledged frames awaiting W (B={threshold}): {debt}")
        counts = list(map(count, peers))
        crowded = await fresh_speed()
        remaining = [link.await_w[direction][sid] for sid in sids]
        verdict(counts == list(map(count, peers)) and within_budget(remaining)
                and not any(p.problem() for p in peers), "parked streams stayed blocked and alive")
        verdict(crowded >= .5 * alone,
                f"{kind} fresh transfer alongside {args.streams} parked peers: {alone} -> {crowded} MiB/s")
    finally:
        # Winsock can flush queued uploads after transport.abort(). Explicitly
        # reset just these test clients before unpausing any target. Otherwise
        # the "after" interval can still contain bulk data from departed peers.
        if upload:
            senders = [task for peer in peers for task in peer.tasks]
            for task in senders:
                task.cancel()
            await asyncio.gather(*senders, return_exceptions=True)
            for client in clients:
                try:
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
                finally:
                    client.close()
        for peer in peers:
            for writer in peer.writers:
                with suppress(OSError, RuntimeError, AttributeError):
                    writer.get_extra_info("socket").setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
                    writer.transport.abort()
        await asyncio.gather(*(peer.stop() for peer in peers))
        for transport in paused:
            with suppress(OSError, RuntimeError):
                transport.resume_reading()
        del state["park"]
    async with asyncio.timeout(6):
        while not set(sids).issubset(set(link.ids("down", b"X", 0)) | set(link.ids("up", b"X", 0))):
            await asyncio.sleep(.05)
    log(f"{kind} confirmed X for all {len(sids)} paused streams before recovery measurement")
    after = await fresh_speed()
    log("RESULT park " + json.dumps(dict(kind=kind, rtt=args.rtt, mode=args.flow, alone=alone,
                                         crowded=crowded, after=after, ratio=round(crowded / alone, 3),
                                         parked=rows, remaining=remaining)))
    verdict(after >= .8 * alone and same_tunnel(bench, link), f"{kind} recovery on the original tunnel")


async def park(bench, args):
    await bench.ready("http")
    link = bench.link("http")
    for kind in (["download", "upload"] if args.kind == "both" else [args.kind]):
        await park_direction(bench, link, args, kind)


async def mix(bench, args):
    """Three new modes and both legacy boolean profiles on one app, before and after restart."""
    names = tuple(MIX)
    rows = []
    stamps = {}
    for attempt in ("first start", "after app restart"):
        for name in names:
            stamps[name] = await bench.ready(name, previous=stamps.get(name, 0), timeout=60)
        links = {name: bench.link(name) for name in names}
        flows = {}
        try:
            for name in names:
                links[name].delay["up"] = links[name].delay["down"] = args.rtt / 2000
                flows[name] = Flows(bench, name)
                await flows[name].start(1, 1)
            await asyncio.sleep(max(8, 40 * args.rtt / 1000))
            before = {name: flows[name].counts() for name in names}
            t0 = monotonic()
            await asyncio.sleep(6)
            took = monotonic() - t0
            for name in names:
                d0, u0 = before[name]
                d1, u1 = flows[name].counts()
                va.require(not flows[name].problem() and not loss(bench, links[name], flows[name].port),
                           f"{name}: transfer ended during the measurement")
                rows.append(dict(attempt=attempt, profile=name, highest=dict(links[name].highest),
                                 down_mib=round((sum(d1) - sum(d0)) / took / MIB, 3), up_mib=round((sum(u1) - sum(u0)) / took / MIB, 3),
                                 sessions=len(bench.remote.links[bench.ports[name]])))
                log("ROW " + json.dumps(rows[-1]))
        finally:
            for item in flows.values():
                await item.stop()
        if attempt == "first start":
            bench.stop_app()
            await asyncio.sleep(2)
            bench.launched = monotonic()
            bench.start_app()
    log("RESULT mix " + json.dumps(dict(tag=args.tag, rtt=args.rtt, rows=rows, unexpected=bench.remote.unexpected)))
    for row in rows:
        cap = FLOW[MIX[row["profile"]]]
        verdict(min(row["highest"].values()) > cap // 2 and max(row["highest"].values()) <= cap
                and min(row["down_mib"], row["up_mib"]) > 0,
                f"{row['attempt']} {row['profile']} window and verified payload, cap={cap}: {row['highest']}")
    verdict(not bench.remote.unexpected, "each profile sent exactly its own helper command, also after the restart")


RUN = dict(pause=pause, block=block, hog=hog, park=park, mix=mix, matrix=matrix, dyn=dyn, grid=grid, idle=idle, swap=swap, mem=mem, resume=resumecases, slowstart=slowstart,
           notify=notify, webprobe=webprobe, std=std, stuck=stuck)
PRE = dict(slowstart=slowstart_pre, webprobe=web_pre, std=std_pre)


def scan_logs(bench):
    path = bench.config / "logs"
    text = ""
    if path.is_dir():
        for item in path.iterdir():
            with suppress(OSError):
                text += item.read_text(encoding="utf-8", errors="replace")
    needles = {"debug1": "debug1", "Sending command": "Sending command", "helper base64": va.BLOB[200:260],
               "identity file": "identity file", "base64.b64decode": "b64decode", "known_hosts path": "known_hosts"}
    found = {name: text.count(needle) for name, needle in needles.items()}
    log(f"LOGSCAN {len(text)} chars of app log; occurrences {found}")
    return found


async def main(args):
    check_image(args.exe)
    modes = {"http": args.flow}
    if args.scenario == "mix":
        modes = MIX
    elif args.scenario == "grid":
        modes = {f"rtt{rtt}": args.flow for rtt in args.rtts}
    with tempfile.TemporaryDirectory(prefix="sshnet_r5_") as temp:
        specs = {name: ("http", "ok") for name in modes}
        bench = xa.Bench(args.exe.resolve(strict=True), args.identifier, Path(temp), specs, args.interval)
        try:
            await bench.setup()
            if args.scenario == "pause" and not args.buffered_sip:
                old = bench.servers["http"]
                old.close()
                await old.wait_closed()
                server = RawProxy(bench.states["http"])
                bench.servers["http"] = server
                bench.proxy_ports["http"] = server.port
            configure(bench, args, modes)
            if args.scenario in PRE:
                await PRE[args.scenario](bench, args)
            if args.scenario != "resume":
                T_APP[0] = bench.launched = monotonic()
                bench.start_app()
            async with asyncio.timeout(args.limit):
                await RUN[args.scenario](bench, args)
            xa.require_alive(bench)
            with suppress(psutil.Error):
                log(f"SHAPE at end (RSS MiB, threads, handles): {shape(procs(bench, next((v[-1] for v in bench.remote.links.values() if v), None)))}")
            if bench.remote.unexpected:
                verdict(False, f"unexpected SSH request {bench.remote.unexpected}")
            for name, mode in modes.items():
                sessions = bench.remote.links[bench.ports[name]]
                tops = [link.highest for link in sessions]
                cap = FLOW[mode]
                verdict(all(max(t.values()) <= cap for t in tops),
                        f"{name} {mode}: at most {cap} unacknowledged D per direction on every session: {tops}")
                verdict(all(not scan.broken for link in sessions for scan in link.scan.values()),
                        f"{name}: frame boundaries intact")
        except Exception as error:      # noqa: BLE001
            FAILS.append(f"{type(error).__name__}: {error}")
            log(f"ERROR {type(error).__name__}: {error}")
            import traceback as _tb
            for _line in _tb.format_exc().splitlines()[-14:]:
                log("   TRACE " + _line)
            with suppress(Exception):
                bench.show_logs(15)
        finally:
            if hasattr(bench, "config"):
                with suppress(OSError):
                    found = scan_logs(bench)
                    verdict(not any(found.values()), "no verbose/command text in persistent logs")
            await bench.teardown()
            relay = getattr(bench, "relay", None)
            if relay is not None:
                relay.server.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=sorted(RUN))
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--identifier", required=True)
    parser.add_argument("--flow", choices=tuple(FLOW), default="stable")
    parser.add_argument("--interval", type=int, default=3)
    parser.add_argument("--limit", type=int, default=900)
    parser.add_argument("--rtts", type=int, nargs="+", default=[50, 100, 200], help="round trip ms")
    parser.add_argument("--ns", type=int, nargs="+", default=[1, 8])
    parser.add_argument("--kinds", nargs="+", default=["download", "upload", "both"])
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--seconds", type=float, default=5)
    parser.add_argument("--case", choices=("drop", "lat", "stall"), default="drop")
    parser.add_argument("--kind", choices=("download", "upload", "both"), default="both")
    parser.add_argument("--streams", type=int, default=8)
    parser.add_argument("--rtt", type=int, default=200)
    parser.add_argument("--dirs", choices=("up", "down", "both"), default="both")
    parser.add_argument("--rate", type=int, default=32768)
    parser.add_argument("--fault-delay", type=int, default=300, help="one-way ms during the fault")
    parser.add_argument("--pre", type=float, default=10)
    parser.add_argument("--hold", type=float, default=80)
    parser.add_argument("--post", type=float, default=15)
    parser.add_argument("--pauses", type=float, nargs="+", default=[2.6, 2.6, 2.6, 1.0, 2.6, 2.6])
    parser.add_argument("--mode", choices=("client", "half", "rst", "close", "kill", "stay"), default="client")
    parser.add_argument("--delay", type=int, default=0, help="one-way ms for swap")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--dir", choices=("up", "down", "both"), default="up")
    parser.add_argument("--start-delay", type=float, default=0)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--auth-delay", type=float, default=0)
    parser.add_argument("--watch", type=float, default=60)
    parser.add_argument("--cycles", type=int, nargs="+", default=[5, 2, 3])
    parser.add_argument("--status", type=int, default=403)
    parser.add_argument("--tunnel", choices=("auto", "standard"), default="auto")
    parser.add_argument("--jitter", type=int, default=0, help="uniform extra one-way delay per chunk, ms")
    parser.add_argument("--buffered-sip", action="store_true",
                        help="replay the original pause case with asyncio transport read-ahead")
    parser.add_argument("--helper-timeout", type=int, default=0, help="profile helperStartupTimeoutSeconds")
    parser.add_argument("--min-peak", type=int, default=0, help="least unacknowledged frames before the drop is applied")
    args = parser.parse_args()
    args.tag = "v" + json.loads((ROOT / "package.json").read_bytes())["version"] + "/" + ("mixed" if args.scenario == "mix" else args.flow)
    if not (1 <= args.streams <= 64 and 256 <= args.rate <= 16 * MIB and 1 <= args.repeats <= 3
            and 1 <= len(args.rtts) <= 12 and all(0 <= r <= 4000 for r in args.rtts)
            and 0 <= args.rtt <= 4000 and 0 <= args.jitter <= 500 and 0 <= args.delay <= 200
            and 1 <= args.limit <= 2400 and 1 <= args.rounds <= 6 and 1 <= args.repeat <= 5
            and 1 <= args.seconds <= 60 and 1 <= args.watch <= 240 and 1 <= args.hold <= 180
            and 3 <= args.interval <= 60 and 0 <= args.start_delay <= 180 and 0 <= args.auth_delay <= 180
            and 0 <= args.fault_delay <= 2000 and 3 <= args.pre <= 60 and 3 <= args.post <= 90
            and len(args.ns) <= 4 and all(1 <= n <= 16 for n in args.ns)
            and set(args.kinds) <= {"download", "upload", "both"}
            and 1 <= len(args.pauses) <= 12 and all(0 < n <= 15 for n in args.pauses)
            and len(args.cycles) <= 5 and all(1 <= n <= 8 for n in args.cycles)
            and 0 <= args.min_peak <= FLOW[args.flow]
            and (not args.helper_timeout or 5 <= args.helper_timeout <= 180)):
        parser.error("outside the bounds of this harness")
    if args.scenario in ("dyn", "grid"):
        if args.case == "drop" and args.hold < 80:
            parser.error("a drop must span at least 80 seconds")
        if args.case == "lat" and args.hold < 20:
            parser.error("hold the changed route for at least 20 seconds")
        if args.streams > 16 or args.kind == "both" and args.streams < 2:
            parser.error("use at most 16 streams, at least two for bidirectional traffic")
    if args.scenario == "grid" and (not 1 <= len(set(args.rtts)) == len(args.rtts) <= 3
                                    or min(args.rtts) < 50 or max(args.rtts) > 400 or args.streams > 8):
        parser.error("grid uses 1..3 distinct RTTs in 50..400 ms and up to 8 streams per profile")
    if args.scenario == "swap" and (args.rounds != 1 or args.mode not in ("client", "half", "rst")):
        parser.error("run a single swap round with --mode client, half or rst")
    if args.scenario == "block" and (args.dir == "both" or args.dir == "down" and args.mode == "kill"):
        parser.error("block requires a single direction, kill is upload only")
    if args.scenario == "park" and not (1 <= args.streams <= 16 and 20 <= args.rtt <= 300):
        parser.error("park requires 1..16 peers and 20..300 ms RTT")
    if args.scenario == "hog" and (args.streams > 32 or args.kind == "both" or args.rate > 65536):
        parser.error("hog requires --kind upload or download, up to 32 peers and at most 65536 B/s")
    if args.scenario == "idle" and (args.flow != "throughput" or args.streams > 16 or args.rtt < 100):
        parser.error("idle requires --flow throughput, at most 16 streams and RTT >= 100 ms")
    if args.scenario == "webprobe" and args.status not in (200, 400, 403, 404, 405, 407, 501, 502, 503):
        parser.error("unsupported HTTP status")
    JITTER[0] = args.jitter / 1000
    print(sys.version.split()[0], args.scenario, args.tag, flush=True)
    asyncio.run(main(args))
    log(f"SUMMARY {args.scenario} [{args.tag}]: " + ("ALL CHECKS PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}"))
    sys.exit(1 if FAILS else 0)
