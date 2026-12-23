"""Helper checks on disposable loopback sockets.

Runs the product helper exactly as the client asks a server to run it
(python -I -B -u -c 'import base64;exec(...)' PORT) in a private temp dir.

  queue     64 active slots, 64 waiting places, 500 ms grace, overflow, FIFO, waiter hang-up
  gfuzz     malformed / duplicated / unearned G, late frames, per-stream window overrun
  churn     isolated Linux namespace only, blocked stdout + at most 6000 resets, memory/threads sampled, then full recovery check
  hbdelay   heartbeat queueing delay with a realistic elastic link buffer at RATE bytes/s
"""

import argparse
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import random
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_helper import HEADER, HELPER, HOST, LINGER  # noqa: E402

RESULTS = []


def note(text):
    print(text, flush=True)


def verdict(ok, text):
    RESULTS.append(ok)
    note(("PASS " if ok else "FAIL ") + text)


class Helper:
    def __init__(self, source, guard=120):
        with socket.socket() as probe:
            probe.bind((HOST, 0))
            self.port = probe.getsockname()[1]
        blob = base64.b64encode(Path(source).read_bytes()).decode("ascii")
        code = f'import base64;exec(base64.b64decode("{blob}"))'
        self.home = tempfile.TemporaryDirectory(prefix="sshnet_r3_helper_")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive") if k in os.environ}
        env.update({k: self.home.name for k in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "APPDATA", "LOCALAPPDATA")})
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-u", "-c", code, str(self.port)], cwd=self.home.name, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        def expire():
            note(f"FAIL test watchdog expired after {guard:.1f}s")
            self.proc.kill()
        self.timer = threading.Timer(guard, expire)
        self.timer.start()
        self.challenge = None

    def __enter__(self):
        try:
            if self.read() != (b"R", self.port, b""):
                raise RuntimeError("Not the test helper's loopback port")
            kind, sid, self.challenge = self.read()
            if (kind, sid) != (b"P", 0) or len(self.challenge) != 16:
                raise RuntimeError("Invalid initial challenge")
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *exc):
        self.timer.cancel()
        if self.proc.poll() is None:
            self.proc.kill()      # our own child only
        self.proc.wait(5)
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                pipe.close()
            except OSError:
                pass
        self.home.cleanup()

    def exact(self, size):
        data = bytearray()
        while len(data) < size:
            chunk = self.proc.stdout.read(size - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)

    def read(self):
        header = self.exact(HEADER.size)
        if header is None:
            return None, None, None
        kind, sid, size = HEADER.unpack(header)
        if size > 16384:
            raise RuntimeError("Invalid frame length")
        payload = self.exact(size) if size else b""
        return kind, sid, payload

    def send(self, kind, sid, data=b""):
        try:
            view = memoryview(HEADER.pack(kind, sid, len(data)) + data)
            while view:
                size = self.proc.stdin.write(view)
                if not size:
                    return False
                view = view[size:]
            return True
        except OSError:
            return False

    def ack(self):
        self.send(b"A", 0, self.challenge)

    def next(self, want=None, auto=True):
        """Read frames, auto-answering P and (optionally) granting G for D."""
        while True:
            kind, sid, data = self.read()
            if kind is None:
                return None, None, None
            if kind == b"P":
                self.challenge = data
                self.ack()
                continue
            if kind == b"D" and auto:
                self.send(b"G", 0)
            if want is None or kind in want:
                return kind, sid, data

    def exit_within(self, seconds):
        try:
            return self.proc.wait(seconds)
        except subprocess.TimeoutExpired:
            return None

    def usage(self):
        pid = self.proc.pid
        if sys.platform == "linux":
            fields = {}
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                key, _, value = line.partition(":")
                fields[key] = value.strip()
            return int(fields["VmRSS"].split()[0]) * 1024, int(fields["Threads"])
        import psutil
        proc = psutil.Process(pid)
        return proc.memory_info().rss, proc.num_threads()


def closed_within(sock, seconds):
    """Seconds until the helper closes or resets this socket, or None."""
    sock.settimeout(seconds)
    begin = monotonic()
    try:
        data = sock.recv(1)
        return monotonic() - begin if data == b"" else None
    except ConnectionError:
        return monotonic() - begin
    except (socket.timeout, TimeoutError):
        return None


def connect():
    sock = socket.create_connection((HOST, PORT[0]), timeout=4)
    return sock


PORT = [0]


def queue(source):
    with Helper(source) as h:
        PORT[0] = h.port
        h.ack()
        active = []
        for sid in range(1, 65):
            active.append(connect())
            kind, got, _ = h.next()
            assert (kind, got) == (b"O", sid), (kind, got)
        note("64 active streams opened (O 1..64)")

        # Open one full batch, then one genuine overflow socket before grace ends.
        def waiting(_):
            sock = connect()
            return sock, monotonic()

        with ThreadPoolExecutor(max_workers=8) as pool:
            waiters = list(pool.map(waiting, range(64)))
        with connect() as overflow:
            took = closed_within(overflow, 2)
            verdict(took is not None and took < .3, f"129th connection refused immediately ({took}s)")
        times = []
        for waiter, started in waiters:
            with waiter:
                closed = closed_within(waiter, 2)
                times.append(None if closed is None else monotonic() - started)
        verdict(all(t is not None and .4 <= t <= 1.2 for t in times),
                f"64 queued sockets closed after the 0.5s grace: {[t and round(t, 2) for t in times]}")

        # FIFO promotion: three waiters with distinct bytes, two slots freed.
        w = []
        for tag in (b"first", b"second", b"third"):
            s = connect()
            s.sendall(tag)
            w.append(s)
            sleep(.02)
        h.send(b"X", 1)
        h.send(b"X", 2)
        seen = {}
        deadline = monotonic() + 3
        while len(seen) < 2 and monotonic() < deadline:
            kind, sid, data = h.next()
            if kind == b"D":
                seen[sid] = data
                h.send(b"W", sid)
        verdict(seen == {65: b"first", 66: b"second"}, f"waiters promoted in FIFO order: {seen}")
        third = closed_within(w[2], 2)
        verdict(third is not None, f"the unpromoted third waiter was closed after {third and round(third, 2)}s")
        active[0].close()
        active[1].close()

        # A waiter that hangs up while queued, then a slot becomes free.
        gone = connect()
        gone.close()                      # FIN while waiting
        sleep(.1)
        h.send(b"X", 3)
        active[2].close()
        frames = []
        deadline = monotonic() + 2
        while monotonic() < deadline:
            kind, sid, data = h.next()
            frames.append((kind, sid))
            if kind in (b"F", b"X") and sid == 67:
                break
        verdict((b"O", 67) in frames and frames[-1] in ((b"F", 67), (b"X", 67)),
                f"a hung-up waiter is promoted then ended, no leak: {frames}")
        if frames[-1] == (b"F", 67):
            h.send(b"F", 67)              # our half closes too -> helper frees the slot
        # Slot accounting after all of the above: exactly 64 must fit again.
        sleep(.3)
        for sock in w:
            sock.close()
        h.send(b"X", 65)
        h.send(b"X", 66)
        sleep(.3)
        fresh = []
        opened = 0
        # streams now active: 4..64 = 61 -> three more must be admitted, the fourth must wait.
        for _ in range(3):
            fresh.append(connect())
            kind, sid, _ = h.next(want=(b"O",))
            opened += kind == b"O"
        extra = connect()
        waited = closed_within(extra, 2)
        verdict(opened == 3 and waited is not None and .4 <= waited <= 1.2,
                f"slot count exact after churn: 3 admitted, next one queued then closed after {waited and round(waited, 2)}s")
        verdict(h.proc.poll() is None, "helper still alive after queue tests")
        for sock in active + fresh + [extra]:
            sock.close()


def expect_exit(source, label, action, want=1):
    with Helper(source, guard=20) as h:
        PORT[0] = h.port
        h.ack()
        action(h)
        h.proc.stdin.flush()
        code = h.exit_within(3)
        verdict(code == want, f"{label}: helper exit code {code}")


def gfuzz(source):
    expect_exit(source, "unearned G with nothing in flight", lambda h: h.send(b"G", 0))
    expect_exit(source, "G with a stream id", lambda h: h.send(b"G", 5))
    expect_exit(source, "G with a payload", lambda h: h.send(b"G", 0, b"x"))
    expect_exit(source, "unknown frame type", lambda h: h.send(b"Z", 1))
    expect_exit(source, "A with a wrong length", lambda h: h.send(b"A", 0, b"123"))
    expect_exit(source, "D with zero length", lambda h: h.send(b"D", 1, b""))
    expect_exit(source, "D longer than 16384", lambda h: h.send(b"D", 1, b"x" * 16385))
    expect_exit(source, "W with a payload", lambda h: h.send(b"W", 1, b"x"))

    def duplicate(h):
        sock = connect()
        h.next(want=(b"O",))
        sock.sendall(b"!")
        kind, sid, data = h.next(want=(b"D",), auto=False)
        h.send(b"G", 0)       # the earned credit
        h.send(b"G", 0)       # a duplicate
        sock.close()
    expect_exit(source, "duplicated G for one D", duplicate)

    with Helper(source, guard=40) as h:
        PORT[0] = h.port
        h.ack()
        # Late and stray frames must be ignored, with the pipe credit still returned.
        h.send(b"D", 999, b"never opened")
        kind, sid, _ = h.next()
        verdict((kind, sid) == (b"G", 0), f"D for an unknown stream returns only G: {(kind, sid)}")
        h.send(b"W", 999)
        h.send(b"F", 999)
        h.send(b"X", 999)
        live = connect()
        kind, sid, _ = h.next()
        assert (kind, sid) == (b"O", 1), (kind, sid)
        h.send(b"X", 1)
        h.send(b"D", 1, b"late")
        h.send(b"F", 1)
        h.send(b"W", 1)
        kind, sid, _ = h.next()
        verdict((kind, sid) == (b"G", 0), f"late D after X returns G only: {(kind, sid)}")
        verdict(closed_within(live, 2) is not None, "X closed the TCP client")
        live.close()

        # Per-stream window overrun: the TCP client never reads.
        deaf = connect()
        other = connect()
        ids = [h.next(want=(b"O",))[1] for _ in range(2)]
        deaf.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        block = os.urandom(16384)
        # Intentionally overrun W on one stream. Keep just one D outstanding
        # on the connection and wait for each G, even across a stream reset.
        sent = grants = writes = resets = 0
        while sent < 4000 and not resets:
            if not h.send(b"D", ids[0], block):
                break
            sent += 1
            while grants < sent:
                kind, sid, data = h.next()
                if (kind, sid, data) == (b"G", 0, b""):
                    grants += 1
                elif (kind, sid) == (b"W", ids[0]):
                    writes += 1
                elif (kind, sid) == (b"X", ids[0]):
                    resets += 1
                else:
                    raise RuntimeError(f"Unexpected flow response: {kind!r}/{sid}")
        verdict(resets == 1 and sent == grants and sent - writes > 64 and h.proc.poll() is None,
                f"only the blocked stream reset, D={sent}, G={grants}, W={writes}, X={resets}")
        # The other stream and the helper keep working, and the global credit is intact.
        other.sendall(b"still fine")
        got = b""
        deadline = monotonic() + 3
        while got != b"still fine" and monotonic() < deadline:
            kind, sid, data = h.next()
            if kind == b"D" and sid == ids[1]:
                got += data
                h.send(b"W", sid)
        verdict(got == b"still fine", "another stream still transfers after the overrun")
        payload = os.urandom(128 * 16384)
        echoed = bytearray()

        def drain():                      # the TCP client reads while we send
            other.settimeout(8)
            try:
                while len(echoed) < len(payload):
                    chunk = other.recv(65536)
                    if not chunk:
                        return
                    echoed.extend(chunk)
            except OSError:
                pass

        drainer = threading.Thread(target=drain, daemon=True)
        drainer.start()
        complete = True
        for i in range(0, len(payload), 16384):
            h.send(b"D", ids[1], payload[i:i + 16384])
            # wait for G and W so both windows stay respected
            need = {(b"G", 0), (b"W", ids[1])}
            while need:
                kind, sid, _ = h.next()
                if kind is None:
                    complete = False
                    break
                if (kind, sid) not in need:
                    raise RuntimeError(f"Unexpected healthy-stream credit: {kind!r}/{sid}")
                need.remove((kind, sid))
            if not complete:
                break
        drainer.join(10)
        verdict(complete and bytes(echoed) == payload,
                "128 frames to the other stream arrive intact, each with its G and W")
        deaf.close()
        other.close()


def churn(source, total):
    with Helper(source, guard=110) as h:
        PORT[0] = h.port
        h.ack()
        begin = monotonic()
        base = h.usage()
        seeds = {}
        fillers = []
        for index in range(8):
            sock = connect()
            sock.settimeout(None)
            rng = random.Random(1000 + index)
            data = rng.randbytes(16 * 16384)
            seeds[index] = data
            sock.sendall(data)
            fillers.append(sock)
        sleep(1)
        peak = [base[0], base[1]]
        stop = threading.Event()
        pacing = threading.Lock()
        next_start = [monotonic()]

        def sample():
            while not stop.is_set():
                try:
                    rss, threads = h.usage()
                except Exception:
                    stop.set()
                    return
                if rss - base[0] >= 24 * 2**20 or threads > base[1] + 2:
                    stop.set()
                    return
                peak[0] = max(peak[0], rss)
                peak[1] = max(peak[1], threads)
                sleep(.2)

        threading.Thread(target=sample, daemon=True).start()
        failures = [0]

        def resets(count):
            for index in range(count):
                with pacing:
                    sleep(max(0., next_start[0] - monotonic()))
                    next_start[0] = monotonic() + .006
                if stop.is_set() or monotonic() - begin > 45:
                    failures[0] += count - index
                    return
                try:
                    with socket.socket() as sock:
                        sock.settimeout(3)
                        sock.connect((HOST, h.port))
                        sleep(.001)
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER)
                except OSError:
                    failures[0] += 1
                if (index + 1) % 32 == 0:
                    sleep(.01)

        workers = [threading.Thread(target=resets, args=(total // 4,)) for _ in range(4)]
        for t in workers:
            t.start()
        for t in workers:
            t.join()
        took = monotonic() - begin
        sleep(1)
        exceeded = stop.is_set()
        stop.set()
        alive = h.proc.poll() is None
        if exceeded:
            raise RuntimeError("Resource guard stopped the reset case")
        after = h.usage() if alive else (0, 0)
        verdict(alive and failures[0] == 0,
                f"{total} abortive connections with stdout blocked in {took:.1f}s, connect failures {failures[0]}, helper alive={alive}")
        note(f"  helper RSS base {base[0] / 2**20:.1f} MiB -> peak {peak[0] / 2**20:.1f} MiB -> after {after[0] / 2**20:.1f} MiB; "
             f"threads base {base[1]} peak {peak[1]} after {after[1]}")
        verdict(peak[0] - base[0] < 24 * 2**20 and peak[1] <= base[1] + 2, "memory and threads stay bounded during the storm")
        if not alive:
            return
        # Resume reading: the 8 original streams must deliver their bytes intact.
        got = {}
        frames = dict(O=0, X=0, F=0, D=0, other=0)
        expected_total = sum(len(v) for v in seeds.values())
        received = 0
        deadline = monotonic() + 30
        while received < expected_total and monotonic() < deadline:
            kind, sid, data = h.next()
            if kind is None:
                break
            name = kind.decode()
            frames[name if name in frames else "other"] += 1
            if kind == b"D":
                got.setdefault(sid, bytearray()).extend(data)
                received += len(data)
                h.send(b"W", sid)
        intact = sorted(bytes(v) for v in got.values()) == sorted(seeds.values())
        verdict(intact, f"after output resumes the 8 original streams deliver all {expected_total} bytes intact "
                        f"(frames drained so far: {frames})")
        # A brand-new connection works in both directions.
        new = connect()
        new.settimeout(5)
        new.sendall(b"hello after the storm")
        sid_new = None
        data_new = b""
        deadline = monotonic() + 10
        while data_new != b"hello after the storm" and monotonic() < deadline:
            kind, sid, data = h.next()
            if kind == b"D" and sid not in got:
                sid_new = sid
                data_new += data
                h.send(b"W", sid)
        reply = os.urandom(5000)
        if sid_new:
            h.send(b"D", sid_new, reply)
        back = bytearray()
        try:
            while len(back) < len(reply):
                chunk = new.recv(65536)
                if not chunk:
                    break
                back.extend(chunk)
        except OSError:
            pass
        verdict(data_new == b"hello after the storm" and bytes(back) == reply,
                f"a new connection after the storm transfers both ways (stream id {sid_new})")
        verdict(h.proc.poll() is None, "helper alive at the end; lease renewed by valid replies only")
        for sock in fillers + [new]:
            sock.close()


def hbdelay(source, streams, rate, duration):
    """Uploads from TCP clients. The link drains an elastic buffer at RATE and the
    client grants G only when a frame has crossed the link, like the real client."""
    # The common interval starts only once every stream has delivered data.
    # A full rotation can itself take 32s at 4 KiB/s with eight 16 KiB frames.
    rotation = streams * 16384 / rate
    with Helper(source, guard=duration + 90 + 4 * rotation) as h:
        PORT[0] = h.port
        h.ack()
        last_ack = start = monotonic()
        buffer = deque()
        buffered = [0]
        lock = threading.Condition()
        eof = [False]

        def slurp():                      # sshd + TCP buffers: read as fast as the helper writes
            while True:
                chunk = h.proc.stdout.read(65536)
                if not chunk:
                    with lock:
                        eof[0] = True
                        lock.notify()
                    return
                with lock:
                    while buffered[0] > 4 * 2**20 and not stop.is_set():
                        lock.wait(.25)
                    if stop.is_set():
                        return
                    buffer.append(chunk)
                    buffered[0] += len(chunk)
                    lock.notify()

        stop = threading.Event()
        threading.Thread(target=slurp, daemon=True).start()
        socks = {}

        def feed(sid, sock):
            rng = random.Random(sid)
            try:
                while not stop.is_set():
                    sock.sendall(rng.randbytes(65536))
            except OSError:
                pass

        for sid in range(1, streams + 1):
            sock = connect()
            sock.settimeout(None)
            socks[sid] = sock
        pending = bytearray()
        budget = monotonic()
        counts = {}
        rngs = {}
        expect = {}
        gaps = []
        peak_buffer = 0
        opened = 0
        code = None
        corrupt = False

        def take(size):
            nonlocal budget, peak_buffer
            while len(pending) < size:
                with lock:
                    while not buffer and not eof[0]:
                        lock.wait(1)
                    if not buffer:
                        return None
                    chunk = buffer.popleft()
                    peak_buffer = max(peak_buffer, buffered[0])
                    buffered[0] -= len(chunk)
                    lock.notify_all()
                # the link: RATE bytes per second
                budget = max(budget, monotonic() - 1) + len(chunk) / rate
                delay = budget - monotonic()
                if delay > 0:
                    sleep(delay)
                pending.extend(chunk)
            data = bytes(pending[:size])
            del pending[:size]
            return data

        first = {}
        last = {}
        while len(first) < streams or min(last.values()) - max(first.values()) < duration:
            header = take(HEADER.size)
            if header is None:
                break
            kind, sid, size = HEADER.unpack(header)
            if size > 16384:
                raise RuntimeError("Invalid frame length")
            data = take(size) if size else b""
            if data is None:
                break
            now = monotonic()
            if kind == b"O":
                opened += 1
                if opened == streams:
                    for item in socks.items():
                        threading.Thread(target=feed, args=item, daemon=True).start()
            elif kind == b"D":
                h.send(b"G", 0)
                h.send(b"W", sid)
                rng = rngs.setdefault(sid, random.Random(sid))
                want = expect.setdefault(sid, bytearray())
                while len(want) < len(data):
                    want.extend(rng.randbytes(65536))
                if bytes(want[:len(data)]) != data:
                    corrupt = True
                del want[:len(data)]
                counts[sid] = counts.get(sid, 0) + len(data)
                first.setdefault(sid, now)
                last[sid] = now
            elif kind == b"P":
                h.send(b"A", 0, data)
                gaps.append(now - last_ack)
                note(f"  ping crossed the link at {now - start:6.2f}s, {now - last_ack:5.2f}s after the previous ACK "
                     f"(queueing delay {now - last_ack - 10:5.2f}s), link buffer {buffered[0] // 1024} KiB")
                last_ack = now
        elapsed = monotonic() - start
        code = h.exit_within(1)
        stop.set()
        total = sum(counts.values())
        worst = max(gaps) - 10 if gaps else None
        note(f"hbdelay streams={streams} rate={rate} B/s: {elapsed:.1f}s, {total / 1024:.0f} KiB verified "
             f"({total / elapsed / 1024:.2f} KiB/s), per stream KiB {sorted(v // 1024 for v in counts.values())}, "
             f"pings {len(gaps)}, worst heartbeat queueing delay {worst if worst is None else round(worst, 2)}s, "
             f"peak link buffer {peak_buffer // 1024} KiB, corrupt={corrupt}, helper exit code={code}")
        shared = min(last.values()) - max(first.values()) if len(first) == streams else 0
        verdict(code is None and not corrupt and shared >= duration and bool(gaps)
                and max(gaps) < 60 and .7 * rate <= total / elapsed <= rate * 1.1
                and min(counts.values()) >= .25 * rate * duration / streams,
                f"lease kept across {shared:.2f}s shared verified transfer at {rate} B/s")
        for sock in socks.values():
            sock.close()


if __name__ == "__main__":
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        sys.exit("Run as an ordinary user")
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("queue", "gfuzz", "churn", "hbdelay"))
    parser.add_argument("--helper", type=Path, default=HELPER)
    parser.add_argument("--private-churn", action="store_true")
    parser.add_argument("--streams", type=int, default=8)
    parser.add_argument("--rate", type=int, default=32768)
    parser.add_argument("--duration", type=float, default=125)
    parser.add_argument("--total", type=int, default=6000)
    args = parser.parse_args()
    if args.helper.resolve(strict=True) != HELPER.resolve(strict=True):
        parser.error("Use the helper from this checkout")
    if not (1 <= args.streams <= 32 and 4096 <= args.rate <= 16 << 20 and 30 <= args.duration <= 600):
        parser.error("Invalid stream count, byte rate or duration")
    if args.mode == "churn":
        if (not args.private_churn or sys.platform != "linux"
                or {name for _, name in socket.if_nameindex()} != {"lo"}
                or not 4 <= args.total <= 6000 or args.total % 4):
            parser.error("Reset stress is disabled outside a private loopback-only Linux sandbox. "
                         "Requires --private-churn and 4..6000 requests in multiples of four")
    note(f"{sys.platform} {sys.version.split()[0]} {args.mode}")
    if args.mode == "queue":
        queue(args.helper)
    elif args.mode == "gfuzz":
        gfuzz(args.helper)
    elif args.mode == "churn":
        churn(args.helper, args.total)
    else:
        hbdelay(args.helper, args.streams, args.rate, args.duration)
    note(f"SUMMARY {args.mode}: {sum(RESULTS)}/{len(RESULTS)} checks passed")
    sys.exit(0 if RESULTS and all(RESULTS) else 1)
