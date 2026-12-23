"""Latency, bandwidth and outage tests for the isolated Windows smoke build.

Use only the checked-in helper and the
loopback SSH, key, proxy and child-process isolation in the older fixtures.
"""

import argparse
import asyncio
from collections import deque
from contextlib import suppress
import hashlib
from pathlib import Path
import random
import socket
import struct
import sys
import tempfile
from time import monotonic
import traceback

import asyncssh

sys.path.insert(0, str(Path(__file__).resolve().parent))
import extra_app as xa  # noqa: E402

va = xa.va
log = va.log
require = va.require
DIRECTIONS = ("up", "down")   # app to helper, helper to app


class Link(xa.Link):
    """Measure D frames in flight until their G arrives at the original sender."""

    def __init__(self, *args):
        super().__init__(*args)
        self.jitter = 0
        self.pending = {d: deque() for d in DIRECTIONS}
        self.peak = dict(up=0, down=0)
        self.highest = dict(up=0, down=0)
        self.peak_bytes = dict(up=0, down=0)
        self.frame_total = dict(up=0, down=0)
        self.byte_total = dict(up=0, down=0)
        self.armed = None
        self.fault = asyncio.Event()
        self.limited_bytes = dict(up=0, down=0)
        self.blocked = {}
        for direction, mark in zip(DIRECTIONS, ("a", "p")):
            self.scan[direction + "_src"] = xa.Scan(
                lambda k, s, n, t, d=direction, m=mark: self.sent(d, k, s, n, t, m))

    def sent(self, direction, kind, sid, size, now, mark):
        self.seen(direction, kind, now, mark, sid=sid)
        if direction == "down" and kind == b"D":
            self.blocked[sid] = self.blocked.get(sid, 0) + 1
        if direction == "up" and kind == b"W":
            self.blocked[sid] = self.blocked.get(sid, 0) - 1
        if kind != b"D":
            return
        queue = self.pending[direction]
        queue.append(size)
        self.frame_total[direction] += 1
        self.byte_total[direction] += size
        self.peak[direction] = max(self.peak[direction], len(queue))
        self.highest[direction] = max(self.highest[direction], len(queue))
        self.peak_bytes[direction] = max(self.peak_bytes[direction], sum(queue))
        if self.armed:
            directions, rate, minimum, active, floors = self.armed
            # Both senders must reach the minimum during warm-up. Their
            # individual credit returns can be out of phase at the drop.
            if all(self.peak[d] >= minimum and len(self.pending[d]) >= active[d]
                   and sum(self.pending[d]) >= floors[d] for d in directions):
                self.armed = None
                for d in directions:
                    self.rate[d] = rate
                self.fault_at = now
                self.flight = {d: (len(self.pending[d]), sum(self.pending[d])) for d in directions}
                self.fault.set()

    def seen(self, direction, kind, now, mark, tally=True, sid=None):
        super().seen(direction, kind, now, mark, tally, sid)
        if kind == b"G" and not tally:
            self.pending["up" if direction == "down" else "down"].popleft()

    async def pipe(self, direction, read, write, src, dst, on_end=None):
        """Keep ordering and the R3 buffer cap. Recheck the rate even mid-chunk."""
        queue = asyncio.Queue()
        held = 0
        space = asyncio.Event()
        space.set()
        rng = random.Random(420 + DIRECTIONS.index(direction))

        async def intake():
            nonlocal held
            try:
                while data := await read():
                    now = monotonic()
                    src.feed(data, now)
                    if self.drop[direction]:
                        continue
                    held += len(data)
                    queue.put_nowait((now + self.delay[direction] + rng.random() * self.jitter, data))
                    if held > self.CAP:
                        space.clear()
                        await space.wait()
            except (ConnectionError, asyncssh.Error, OSError):
                pass
            finally:
                queue.put_nowait(None)

        feeder = asyncio.create_task(intake())
        tokens, last = 0.0, monotonic()
        try:
            while item := await queue.get():
                at, data = item
                if at > monotonic():
                    await asyncio.sleep(at - monotonic())
                offset = 0
                while offset < len(data):
                    rate, now = self.rate[direction], monotonic()
                    step = len(data) - offset
                    if rate:
                        step = min(step, 4096)
                        tokens = min(tokens + (now - last) * rate, max(rate * .25, 4096))
                        last = now
                        if tokens < step:
                            await asyncio.sleep(min(.02, (step - tokens) / rate))
                            continue
                        tokens -= step
                    else:
                        tokens, last = 0, now
                    part = data[offset:offset + step]
                    offset += step
                    if self.drop[direction]:
                        continue
                    try:
                        # Both R3 writers hand off the bytes immediately and
                        # may yield in drain(). Account for G before yielding
                        # so a replenished D cannot appear ahead of its G.
                        dst.feed(part, monotonic())
                        await write(part)
                    except (ConnectionError, asyncssh.Error, OSError):
                        continue
                    self.count[direction] += len(part)
                    if rate:
                        # A write that had already started at full speed when
                        # another task armed the limit did not spend tokens.
                        self.limited_bytes[direction] += len(part)
                held -= len(data)
                if held <= self.CAP:
                    space.set()
        finally:
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
            if on_end:
                on_end()


class Flows:
    """Count useful payload only after byte verification at the receiving end."""

    def __init__(self, bench, kind, streams):
        self.port = bench.ports["http"]
        self.state = bench.states["http"]
        self.state["go"].set()
        self.writers = []
        self.tasks = []
        self.downloads = {}
        self.uploads = {}
        self.dirs = {"download": ("up",), "upload": ("down",), "both": DIRECTIONS}[kind]
        self.streams = streams

    async def start(self):
        for index in range(self.streams):
            direction = self.dirs[index % len(self.dirs)]
            if direction == "up":
                name = f"bulk{index}.test"
                self.state["bulk"][name] = index
                self.downloads[index] = 0
            else:
                name = f"sink{index}.test"
                self.uploads[index] = 0
            reader, writer = await asyncio.wait_for(va.open_through("http", self.port, name), 20)
            self.writers.append(writer)
            job = self.pull(index, reader) if direction == "up" else self.push(index, writer)
            self.tasks.append(asyncio.create_task(job))

    async def pull(self, index, reader):
        rng = random.Random(index)
        pending = bytearray()
        while data := await reader.read(65536):
            while len(pending) < len(data):
                pending.extend(rng.randbytes(65536))
            require(pending[:len(data)] == data, f"corrupt download {index} at {self.downloads[index]}")
            del pending[:len(data)]
            self.downloads[index] += len(data)
        raise RuntimeError(f"download {index} ended")

    async def push(self, index, writer):
        rng = random.Random(5000 + index)
        while True:
            writer.write(rng.randbytes(65536))
            await writer.drain()

    def counts(self):
        require("corrupt" not in self.state, str(self.state.get("corrupt")))
        for task in self.tasks:
            if task.done():
                raise RuntimeError(f"transfer ended: {task.exception()!r}")
        return {"up": list(self.downloads.values()),
                "down": [self.state.get("sunk", {}).get(i, 0) for i in self.uploads]}

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        for writer in self.writers:
            writer.transport.abort()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def intact(bench, link):
    xa.require_alive(bench)
    require(link.proc.returncode is None and not link.conn.is_closed()
            and bench.remote.links[link.port] == [link], "original tunnel lost or replaced")
    require(all(not s.broken for s in link.scan.values()), "fixture lost frame boundaries")


async def measure(bench, link, flows, seconds, phase, short=False):
    first, start = flows.counts(), monotonic()
    link.peak = dict(up=0, down=0)
    while (left := start + seconds - monotonic()) > 0:
        await asyncio.sleep(min(left, .5))
        intact(bench, link)
        last = flows.counts()
    elapsed = monotonic() - start
    delta = {d: [b - a for a, b in zip(first[d], last[d])] for d in flows.dirs}
    kib = {d: round(sum(values) / elapsed / 1024, 2) for d, values in delta.items()}
    log(f"{phase} {elapsed:.1f}s verified KiB/s {kib} peak frames {link.peak} "
        f"least bytes per stream {min(map(min, delta.values()))}")
    check = sum if short else min
    require(all(check(values) > 0 for values in delta.values()), f"{phase} stalled stream: {delta}")
    return kib


async def matrix(bench, link, flows, args):
    # The jitter model delays each ordered chunk by 0..150 ms in each direction.
    # Even the full 300 ms jitter penalty must leave 90% of the old 16-frame rate.
    maximum = (args.rtt + 2 * args.jitter) / 1000
    floor = .90 * 256 / maximum
    if args.step:
        await measure(bench, link, flows, 3, "old route RTT 20 ms")
        link.delay.update(up=args.rtt / 2000, down=args.rtt / 2000)
        log(f"STEP RTT 20 -> {args.rtt} ms on the original connection")
    await asyncio.sleep(max(2, 12 * maximum if args.step else 10 * maximum))
    kib = await measure(bench, link, flows, max(5, 12 * maximum), "steady")
    log(f"RESULT matrix {args.kind} base RTT {args.rtt} ms jitter 0..{args.jitter} ms/way "
        f"verified {kib} KiB/s minimum {floor:.2f} KiB/s")
    require(min(kib.values()) >= floor, "throughput below 90% of 256 KiB per RTT")


async def probe(port):
    start = monotonic()
    reader, writer = await va.open_through("http", port, "echo.test")
    handshake = monotonic() - start
    try:
        require(await xa.token_echo(reader, writer, 1024, 90), "echo mismatch")
        return dict(connect=round(handshake, 2), total=round(monotonic() - start, 2))
    finally:
        writer.close()


async def dyn(bench, link, flows, args):
    await asyncio.sleep(5)
    link.peak_bytes = dict(up=0, down=0)
    frames = dict(link.frame_total)
    payload = dict(link.byte_total)
    before = await measure(bench, link, flows, 5, "before")
    # Windows can return 8 KiB reads even with a 16 KiB receive buffer. Use
    # payload bytes per D in this run, independently for each sender. The
    # 4 KiB lower bound is the protocol's minimum for growing a busy window.
    means = {d: (link.byte_total[d] - payload[d]) // max(1, link.frame_total[d] - frames[d])
             for d in flows.dirs}
    windows = {d: max(link.peak[d], args.min_peak) for d in flows.dirs}
    # A transient extra credit during warm-up need not be reproducible at
    # exactly the same instant as another direction's peak.
    required = args.min_peak if len(flows.dirs) == 1 else 0
    active = {d: max(required, (9 * windows[d] + 9) // 10) for d in flows.dirs}
    floors = {d: round(windows[d] * max(4096, .9 * means[d])) for d in flows.dirs}
    log(f"ARM mean D bytes {means} peak bytes {link.peak_bytes} "
        f"required in flight frames {active} and bytes {floors}")
    link.armed = (flows.dirs, args.rate, args.min_peak, active, floors)
    try:
        await asyncio.wait_for(link.fault.wait(), 8)
    except TimeoutError:
        raise RuntimeError(f"could not fill {active} frames carrying {floors} bytes, "
                           f"peak frames {link.peak} bytes {link.peak_bytes}") from None
    log(f"FAULT {args.rate} B/s per direction {flows.dirs} in flight (frames, bytes) {link.flight}")
    during = asyncio.create_task(probe(link.port))
    try:
        await measure(bench, link, flows, args.hold, "limited", short=args.hold < 80)
        elapsed = monotonic() - link.fault_at
        rates = {d: round(link.limited_bytes[d] / elapsed) for d in flows.dirs}
        for d in flows.dirs:
            link.rate[d] = None
        beats = [round(b["ad"] - b["p"], 2) for b in link.beats if b["p"] >= link.fault_at and "ad" in b]
        log(f"CLEAR wire B/s {rates} heartbeat RTT seconds {beats}")
        require(all(0 < rate <= args.rate * 1.05 + 4096 / elapsed for rate in rates.values()),
                "link exceeded the injected rate")
        if args.hold >= 80:
            require(beats and max(beats) < 50, "no timely challenge reply during the drop")
        after_probe = await asyncio.wait_for(probe(link.port), 15)
        during_probe = await asyncio.wait_for(during, 15)
        await asyncio.sleep(4)
        after = await measure(bench, link, flows, 10, "after")
        log(f"RESULT dyn {args.kind} {args.rate} B/s {args.hold}s "
            f"new CONNECT and echo seconds during {during_probe} after {after_probe}")
        require(all(after[d] >= .5 * before[d] for d in flows.dirs), "throughput did not recover")
    finally:
        during.cancel()
        await asyncio.gather(during, return_exceptions=True)


async def outage(bench, link):
    stamp = bench.stamp("http")
    stats = dict(rounds=0, bytes=0)
    await va.echo_round("http", link.port, 262144, stats)
    await asyncio.sleep(12)
    intact(bench, link)
    fault = monotonic()
    link.drop.update(up=True, down=True)
    log("FAULT discarding both directions on the old SSH session")
    await asyncio.wait_for(link.proc.wait(), 70)
    released = monotonic() - fault
    require(45 <= released <= 70 and link.proc.returncode == 1,
            f"expected lease expiry, got helper exit {link.proc.returncode} after {released:.1f}s")
    await bench.ready("http", previous=stamp, timeout=100)
    await va.echo_round("http", link.port, 262144, stats)
    require(link.conn.is_closed() and bench.link("http") is not link, "old session remained open")
    require(bench.link("http").proc.returncode is None, "replacement helper exited")
    log(f"RESULT outage helper exited +{released:.1f}s, same port verified +{monotonic() - fault:.1f}s")


class SlowShell(xa.Remote):
    """Wait longer than the default 30 s before starting the approved helper."""

    async def dispatch(self, session):
        if session.command in self.commands:
            conn = session.get_extra_info("connection")
            with suppress(TimeoutError):
                await asyncio.wait_for(conn.wait_closed(), 35)
            if conn.is_closed():
                return
        await super().dispatch(session)


async def slowstart(bench, link):
    elapsed = monotonic() - bench.remote.connect_times[0]
    require(bench.remote.connections == 1 and elapsed >= 35, "slow shell required a retry")
    await va.echo_round("http", link.port, 131072, dict(rounds=0, bytes=0))
    intact(bench, link)
    log(f"RESULT slowstart 35s shell delay, 45s configured timeout, usable after {elapsed:.1f}s")


_behave = va.behave


async def stalled_target(name, reader, writer, state):
    if name not in ("paused.test", "stall.test"):
        return await _behave(name, reader, writer, state)
    writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
    writer.transport.pause_reading()
    if name == "stall.test":
        await state["finish"].wait()
        return
    await state["read"].wait()
    writer.transport.resume_reading()
    # Send the response only after the full request and its FIN reached us.
    digest = hashlib.sha256()
    while data := await reader.read(65536):
        digest.update(data)
    writer.write(digest.digest() + va.TAIL)
    await writer.drain()


async def wait_blocked(link, ids, minimum):
    """D without W means the app has not finished a write to the local proxy."""
    begin = changed = monotonic()
    last = None
    while True:
        await asyncio.sleep(.2)
        current = link.frames["up"].get(b"W", 0)
        if current != last:
            changed, last = monotonic(), current
        counts = [link.blocked.get(s, 0) for s in ids]
        require(max(counts) <= 64 and sum(counts) <= 4 * len(ids) + 256,
                f"stream credit budget exceeded: {counts}")
        if min(counts) >= 4 and sum(counts) >= minimum and monotonic() - changed >= 2:
            log(f"BLOCKED {len(ids)} streams, {sum(counts)} D awaiting W, "
                f"per stream {min(counts)}..{max(counts)}, no W for 2s")
            return
        require(monotonic() - begin < 35, f"could not reproduce blocked writes: {counts}")


async def half_close(bench, link):
    """A legitimate client finishes sending but still needs the response."""
    gate = bench.states["http"]["read"] = asyncio.Event()
    offset = len(link.events)
    reader, writer = await va.open_through("http", link.port, "paused.test")
    try:
        request = random.Random(47).randbytes(4 << 20)
        writer.write(request)
        writer.write_eof()
        ids = link.ids("down", b"O", offset)
        require(len(ids) == 1, "missing half-close stream")
        await wait_blocked(link, ids, 4)
        gate.set()
        reply = await asyncio.wait_for(reader.read(), 20)
        require(reply == hashlib.sha256(request).digest() + va.TAIL, "response after FIN was truncated")
        for direction in DIRECTIONS:
            require(link.ids(direction, b"F", offset) == ids and not link.ids(direction, b"X", offset),
                    f"invalid {direction} half-close sequence")
        log("PASS paused 4 MiB request, FIN and verified response")
    finally:
        gate.set()
        writer.close()


async def stall_client(sock, port):
    loop = asyncio.get_running_loop()
    sock.setblocking(False)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
    await loop.sock_connect(sock, (xa.HOST, port))
    await loop.sock_sendall(sock, b"CONNECT stall.test:1 HTTP/1.1\r\n\r\n")
    header = b""
    while not header.endswith(b"\r\n\r\n"):
        data = await loop.sock_recv(sock, 1024)
        require(data and len(header) < 1024, "stalled client CONNECT failed")
        header += data
    require(header.startswith(b"HTTP/1.1 200"), f"bad CONNECT reply: {header[:40]!r}")


async def flood(sock):
    loop = asyncio.get_running_loop()
    block = bytes(65536)
    for _ in range(256):
        await loop.sock_sendall(sock, block)
    raise RuntimeError("target accepted 16 MiB without blocking")


async def stuck(bench, link, mode):
    await half_close(bench, link)
    finish = bench.states["http"]["finish"] = asyncio.Event()
    clients, pushers, fresh = [], [], []
    offset = len(link.events)
    try:
        for _ in range(64):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            clients.append(sock)
            await asyncio.wait_for(stall_client(sock, link.port), 5)
        ids = set(link.ids("down", b"O", offset))
        require(len(ids) == 64, "did not occupy 64 distinct slots")
        pushers = [asyncio.create_task(flood(sock)) for sock in clients]
        # Four guaranteed frames per active stream plus a shared pool of 256.
        await wait_blocked(link, ids, 500)
        require(not any(t.done() for t in pushers), "one or more uploads ended before the fault")
        for d in DIRECTIONS:
            require(not link.ids(d, b"X", offset) and not link.ids(d, b"F", offset),
                    "an active stream closed before the fault")
        for task in pushers:
            task.cancel()
        await asyncio.gather(*pushers, return_exceptions=True)
        started = monotonic()
        for sock in clients:
            if mode == "rst":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
            sock.close()
        log(f"FAULT 64 clients disconnected ({mode}), local targets still paused")
        while True:
            intact(bench, link)
            helper = set(link.ids("down", b"X", offset))
            app = set(link.ids("up", b"X", offset))
            missing = ids - helper - app
            if not missing:
                break
            require(monotonic() - started < 55, f"missing resets for {sorted(missing)}")
            await asyncio.sleep(.25)
        recovered = monotonic() - started
        offset = len(link.events)
        # Keep all 64 replacements open at once. A single successful probe
        # would also pass if 63 of the original slots were still leaked.
        for _ in range(64):
            fresh.append(await asyncio.wait_for(va.open_through("http", link.port, "echo.test"), 5))
        replies = await asyncio.gather(*(xa.token_echo(*pair, 1024, 10) for pair in fresh))
        require(all(replies) and len(set(link.ids("down", b"O", offset))) == 64,
                "not all 64 replacement streams carried verified data")
        intact(bench, link)
        log(f"RESULT stuck {mode} freed in {recovered:.1f}s helper X {len(helper)} app X {len(app)} "
            "64 verified replacement streams")
    finally:
        finish.set()
        for task in pushers:
            task.cancel()
        await asyncio.gather(*pushers, return_exceptions=True)
        for sock in clients:
            sock.close()
        for _, writer in fresh:
            writer.close()


async def exercise(bench, args):
    await bench.setup()
    # Exercise the unmodified default for sudden drops. The latency
    # benchmark explicitly selects the high-throughput ceiling.
    options = {}
    if args.limit_in_flight:
        options["flowControl"] = "stable"
    elif args.scenario == "matrix":
        options["flowControl"] = "throughput"
    if args.scenario == "slowstart":
        options.update(helperStartupTimeoutSeconds=45)
    bench.write_profiles(http=options)
    bench.start_app()
    await bench.ready("http", timeout=55)
    link = bench.link("http")
    if args.scenario == "outage":
        await outage(bench, link)
    elif args.scenario == "slowstart":
        await slowstart(bench, link)
    elif args.scenario == "stuck":
        await stuck(bench, link, args.mode)
    else:
        initial = 20 if args.step else args.rtt
        link.delay.update(up=initial / 2000, down=initial / 2000)
        link.jitter = args.jitter / 1000
        flows = Flows(bench, args.kind, args.streams)
        try:
            await flows.start()
            await (matrix if args.scenario == "matrix" else dyn)(bench, link, flows, args)
        finally:
            await flows.stop()
        intact(bench, link)
    xa.require_alive(bench)
    require(not bench.remote.unexpected, f"unexpected SSH requests: {bench.remote.unexpected}")
    if args.limit_in_flight:
        for session in bench.remote.links[link.port]:
            require(max(session.highest.values()) <= 16, f"16-frame limit exceeded: {session.highest}")
    bench.check_resume()


async def run(args):
    with tempfile.TemporaryDirectory(prefix="sshnet_r4_") as temp:
        bench = xa.Bench(args.exe.resolve(strict=True), args.identifier, Path(temp), dict(http=("http", "ok")), 3)
        try:
            async with asyncio.timeout(270):
                await exercise(bench, args)
        except Exception:
            with suppress(Exception):
                bench.show_logs(12)
            raise
        finally:
            await bench.teardown()


def cases(args):
    if args.scenario == "matrix":
        for rtt, jitter in [(500, 0), (800, 0), (1200, 0), (300, 150)]:
            if args.rtt and args.rtt != rtt:
                continue
            for kind in ([args.kind] if args.kind else ["download", "upload"]):
                yield argparse.Namespace(**(vars(args) | dict(rtt=rtt, jitter=jitter, kind=kind)))
    elif args.scenario == "dyn":
        for rate in ([args.rate] if args.rate else [16384, 8192]):
            for kind in ([args.kind] if args.kind else ["download", "upload", "both"]):
                yield argparse.Namespace(**(vars(args) | dict(rate=rate, kind=kind)))
    else:
        yield args


async def main(args):
    # Earlier builds could try alternate local proxy ports on a failed probe.
    # Check the probe policy before launching any process. Bench.setup also
    # checks the unique application ID and SSH isolation markers per case.
    image = args.exe.read_bytes()
    require("无法验证 HTTP CONNECT 转发".encode() in image, "Expected the isolated bidirectional HTTP probe policy")
    require((xa.ROOT / "src-tauri/src/lease_helper.py").read_bytes() in image, "Rebuild the smoke helper")
    del image
    xa.Link = Link
    if args.scenario == "slowstart":
        xa.Remote = SlowShell
    if args.scenario == "stuck":
        va.behave = stalled_target
    failed = []
    for case in cases(args):
        label = " ".join(f"{k}={v}" for k, v in vars(case).items() if k not in ("exe", "identifier"))
        log(f"RUN {label}")
        try:
            await run(case)
        except Exception as exc:
            failed.append(label)
            trace = [str(frame.lineno) for frame in traceback.extract_tb(exc.__traceback__) if frame.filename == __file__]
            log(f"FAIL {type(exc).__name__} at network_app.py lines {', '.join(trace)}: {exc}")
    if failed:
        sys.exit(f"FAILED {failed}")
    if args.scenario == "dyn" and args.hold < 80:
        log("SUMMARY short diagnostic only, rerun with --hold 80 for lease coverage")
    else:
        log(f"SUMMARY {args.scenario}: ALL CHECKS PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=("matrix", "dyn", "outage", "stuck", "slowstart"))
    parser.add_argument("--exe", required=True, type=Path)
    parser.add_argument("--identifier", required=True)
    parser.add_argument("--kind", choices=("download", "upload", "both"))
    parser.add_argument("--streams", type=int, choices=(1, 8))
    parser.add_argument("--rtt", type=int, help="round trip in ms")
    parser.add_argument("--rate", type=int, choices=(8192, 16384))
    parser.add_argument("--hold", type=int, default=80)
    parser.add_argument("--min-peak", type=int, default=16)
    parser.add_argument("--mode", choices=("rst", "close"), default="close")
    parser.add_argument("--step", action="store_true", help="start a matrix transfer at 20 ms before raising RTT")
    parser.add_argument("--limit-in-flight", action="store_true", help="explicitly select stable (16 frames)")
    args = parser.parse_args()
    if sys.platform != "win32" or xa.HOST != "127.0.0.1":
        parser.error("Use the isolated Windows loopback fixture")
    if args.step and (args.scenario != "matrix" or args.rtt not in (800, 1200)):
        parser.error("Use --step with matrix --rtt 800 or 1200")
    if args.limit_in_flight and args.min_peak > 16:
        parser.error("The limited profile permits at most 16 frames in flight")
    args.streams = args.streams or (1 if args.scenario == "matrix" else 8)
    args.jitter = 0
    if args.scenario == "matrix":
        if args.rtt not in (None, 300, 500, 800, 1200):
            parser.error("Choose 300 (jitter), 500, 800 or 1200 ms")
    elif args.scenario == "dyn":
        if args.rtt is None:
            args.rtt = 20
        if not (10 <= args.rtt <= 400 and 16 <= args.min_peak <= 64 and 10 <= args.hold <= 120):
            parser.error("Use RTT 10..400 ms, peak 16..64 frames and hold 10..120 seconds")
    if args.streams == 1 and (args.kind == "both" or (args.scenario == "dyn" and not args.kind)):
        parser.error("Bidirectional traffic requires --streams 8")
    asyncio.run(main(args))
