"""Per-connection loopback listener. Sent over SSH, never installed on disk."""

import os
import sys

if sys.version_info < (3, 8):
    sys.exit("SSHNet Share requires Python 3.8 or newer")

import asyncio
import errno
from collections import OrderedDict, deque
import socket
import struct
import threading
import time

HEADER = struct.Struct("!BII")
MAX_DATA = 16384
FLIGHT_CAP = {"--throughput": 64, "--weak-network": 8}.get(sys.argv[2] if len(sys.argv) == 3 else "", 16)
WINDOW = 64
SPLIT = min(40, FLIGHT_CAP)
MAX_STREAMS = 64
MAX_WAITING = MAX_STREAMS
SLOT_GRACE = 0.5
DRAIN_GRACE = 2
STALL = 45
RESERVED = 4
SHARED = 256
LEASE = 60
INTERVAL = 10
D, W, F, X, A, G, O, P, R = b"DWFXAGOPR"

# Dedicated pipe threads keep the TCP event loop responsive.
callbacks = threading.BoundedSemaphore(128)
streams = {}
waiting = OrderedDict()
last_id = 0


def frame(kind, sid, data=b""):
    return HEADER.pack(kind, sid, len(data)) + data


class Window:
    """One FIFO entry per D started by the pipe writer, independent of W."""

    def __init__(self, cap=FLIGHT_CAP):
        self.cap = cap
        self.pending = deque()
        self.last = self.base = self.drain = None
        self.sparse, self.probes = False, 0
        self.reset(8)

    def reset(self, target):
        self.target = target
        self.count = self.size = self.peak = 0

    def ready(self, now):
        if not self.pending and self.last is not None and now - self.last > 2:
            self.reset(8)
            self.last = self.base = self.drain = None
            self.sparse, self.probes = False, 0
        return len(self.pending) < self.target

    def sent(self, now, size):
        self.pending.append((now, size))

    def grant(self, now):
        if not self.pending:
            raise ValueError("Unexpected G")
        self.peak = max(self.peak, len(self.pending))
        sent, size = self.pending.popleft()
        delay = now - sent
        sparse = self.last is not None and now - self.last > 0.2
        budget = max(0.75, self.cap * 0.04)
        slow = sparse and self.sparse and delay > budget
        self.last, self.sparse = now, sparse
        draining = self.drain is not None and sent < self.drain
        if not draining and self.drain is not None:
            self.base = self.drain = None
        self.base = delay if self.base is None else min(delay, self.base)
        if slow:
            self.drain = now
            self.probes = (self.probes + 1) % 8 if self.target == 2 and len(self.pending) < 2 else 0
            self.reset(3 if self.probes == 7 else 2)
        elif not draining and delay > max(budget, self.base * 3):
            self.drain = now
            self.reset(max(2, self.target // 2))
        elif not draining:
            self.count += 1
            self.size += size
            if self.count >= self.target:
                busy = self.size >= self.target * 4096 and self.peak * 2 >= self.target
                self.reset(min(self.cap, self.target * 2) if busy else self.target)


class Outbox:
    def __init__(self):
        self.changed = threading.Condition()
        self.urgent = deque()
        self.control = deque()
        self.data = OrderedDict()
        self.window = Window()
        self.burst = self.small = 0

    def send(self, kind, sid, payload=b""):
        with self.changed:
            if kind in (P, R):
                self.urgent.append(frame(kind, sid, payload))
            else:
                if kind == O and len(self.control) >= MAX_STREAMS * 3:
                    return False
                if len(self.control) >= MAX_STREAMS * (WINDOW + 6):
                    os._exit(1)
                self.control.append((kind, sid))
            self.changed.notify()
            return True

    def grant(self):
        with self.changed:
            self.window.grant(time.monotonic())
            self.changed.notify()

    async def submit(self, sid, data):
        # One queued D per stream. FIN always follows data.
        ready = asyncio.Event()
        with self.changed:
            self.data[sid] = (data, ready)
            self.changed.notify()
        await ready.wait()

    def discard(self, sid, notify):
        with self.changed:
            self.data.pop(sid, None)
            notify = notify and (O, sid) not in self.control
            self.control = deque(item for item in self.control if item[1] != sid)
            if notify:
                self.control.append((X, sid))
                self.changed.notify()

    def take(self):
        with self.changed:
            while True:
                if self.urgent:
                    return self.urgent.popleft(), None
                now = time.monotonic()
                can_send = self.data and self.window.ready(now)
                if self.control and (not can_send or self.burst < 16):
                    self.burst += 1
                    return frame(*self.control.popleft()), None
                if can_send:
                    sid = next(iter(self.data))
                    if self.window.target == 2 and self.small < 3:
                        sid = next((i for i, (b, _) in self.data.items() if len(b) <= 1024), sid)
                    # O must be serialized before the first D.
                    if (O, sid) in self.control:
                        return frame(*self.control.popleft()), None
                    self.burst = 0
                    data, ready = self.data.pop(sid)
                    self.small = self.small + 1 if len(data) <= 1024 and self.small < 3 else 0
                    self.window.sent(now, len(data))
                    return frame(D, sid, data), ready
                self.changed.wait()


outbox = Outbox()
send = outbox.send


def write_all(data):
    view = memoryview(data)
    while view:
        size = os.write(1, view)
        if size <= 0:
            os._exit(1)
        view = view[size:]


def write_pipe(loop):
    try:
        while True:
            packet, ready = outbox.take()
            write_all(packet)
            if ready is not None:
                loop.call_soon_threadsafe(ready.set)
    finally:
        os._exit(1)


class Lease:
    def __init__(self):
        self.changed = threading.Condition()
        self.challenge = os.urandom(16)
        self.next_ping = time.monotonic()
        self.deadline = self.next_ping + LEASE

    def acknowledge(self, data):
        with self.changed:
            now = time.monotonic()
            if data == self.challenge and now < self.deadline:
                self.challenge = None
                self.deadline = now + LEASE
                self.next_ping = now + INTERVAL
                self.changed.notify()

    def watch(self):
        # Exit releases only our listener and accepted sockets.
        try:
            with self.changed:
                while True:
                    now = time.monotonic()
                    if now >= self.deadline:
                        return
                    if self.challenge is None and now >= self.next_ping:
                        self.challenge = os.urandom(16)
                        send(P, 0, self.challenge)
                    wake = self.deadline if self.challenge else self.next_ping
                    self.changed.wait(wake - now)
        finally:
            os._exit(1)


def read_exact(length):
    data = bytearray()
    while len(data) < length:
        chunk = os.read(0, length - len(data))
        if not chunk:
            os._exit(0)
        data.extend(chunk)
    return bytes(data)


def dispatch(kind, sid, data):
    try:
        stream = streams.get(sid)
        if stream is not None:
            stream.receive(kind, data)
    finally:
        callbacks.release()


def read_pipe(loop, lease):
    try:
        while True:
            kind, sid, length = HEADER.unpack(read_exact(HEADER.size))
            if kind == A and sid == 0 and length == 16:
                lease.acknowledge(read_exact(16))
                continue
            if kind == G and sid == 0 and length == 0:
                outbox.grant()
                continue
            if sid == 0:
                return
            if kind == D and 1 <= length <= MAX_DATA:
                data = read_exact(length)
                # Even late D consumes one G slot. W follows TCP writes.
                send(G, 0)
            elif kind in (W, F, X) and length == 0:
                data = b""
            else:
                return
            callbacks.acquire()
            loop.call_soon_threadsafe(dispatch, kind, sid, data)
    finally:
        os._exit(1)


class Stream:
    borrowed = burst = 0
    recent = deque(maxlen=128)
    changed = None

    def can_send(self):
        n = self.unacked
        if n < RESERVED:
            return True
        if n >= WINDOW or Stream.borrowed >= SHARED or (n >= SPLIT and Stream.burst >= WINDOW - SPLIT):
            return False
        if n < 2 * RESERVED or Stream.borrowed == n - RESERVED:
            return True
        score = Stream.recent.count(self.sid)
        return n < 2 * RESERVED + score and (Stream.borrowed < SHARED - (WINDOW - RESERVED) or score >= 32)

    def __init__(self, sid, sock):
        self.sid = sid
        self.sock = sock
        self.loop = asyncio.get_running_loop()
        if Stream.changed is None:
            Stream.changed = asyncio.Event()
        self.writing = None
        self.unacked = 0
        self.in_credit = WINDOW
        self.inbox = asyncio.Queue(maxsize=WINDOW + 1)  # extra slot for FIN
        self.sent_fin = self.got_fin = self.applied_fin = False
        self.tasks = []
        streams[sid] = self
        self.tasks.append(asyncio.create_task(self.from_tcp()))
        self.tasks.append(asyncio.create_task(self.to_tcp()))

    def close(self, notify=False, clean=False):
        if streams.pop(self.sid, None) is None:
            return
        Stream.borrowed -= max(0, self.unacked - RESERVED)
        Stream.burst -= max(0, self.unacked - SPLIT)
        Stream.changed.set()
        if not clean:
            outbox.discard(self.sid, notify)
        for task in self.tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self.loop.remove_reader(self.sock)
        self.loop.remove_writer(self.sock)
        self.sock.close()
        if waiting:
            promote()

    def finish_if_drained(self):
        if self.sent_fin and self.applied_fin:
            self.close(clean=True)

    def receive(self, kind, data):
        if kind == X:
            self.close()
        elif kind == W and self.unacked:
            if self.unacked > RESERVED:
                Stream.borrowed -= 1
            Stream.burst -= self.unacked > SPLIT
            self.unacked -= 1
            Stream.recent.append(self.sid)
            Stream.changed.set()
            self.finish_if_drained()
        elif kind == D and not self.got_fin and self.in_credit:
            self.in_credit -= 1
            self.inbox.put_nowait(data)
        elif kind == F and not self.got_fin:
            self.got_fin = True
            self.inbox.put_nowait(None)
        else:
            self.close(notify=True)

    async def from_tcp(self):
        try:
            while True:
                data = await self.loop.sock_recv(self.sock, MAX_DATA)
                if not data:
                    self.sent_fin = True
                    send(F, self.sid)
                    self.finish_if_drained()
                    return
                while not self.can_send():
                    Stream.changed.clear()
                    await Stream.changed.wait()
                if self.unacked >= RESERVED:
                    Stream.borrowed += 1
                Stream.burst += self.unacked >= SPLIT
                self.unacked += 1
                await outbox.submit(self.sid, data)
        except (OSError, RuntimeError):
            self.close(notify=True)

    async def to_tcp(self):
        try:
            while True:
                data = await self.inbox.get()
                if data is None:
                    self.sock.shutdown(socket.SHUT_WR)
                    self.applied_fin = True
                    self.finish_if_drained()
                    return
                rest = memoryview(data)
                self.writing = time.monotonic()
                while rest:
                    try:
                        size = self.sock.send(rest[:4096])
                    except (BlockingIOError, InterruptedError):
                        ready = self.loop.create_future()
                        def writable():
                            if not ready.done():
                                ready.set_result(None)
                        self.loop.add_writer(self.sock, writable)
                        try:
                            await ready
                        finally:
                            if self.sock.fileno() >= 0:
                                self.loop.remove_writer(self.sock)
                        continue
                    if size == 0:
                        raise ConnectionError()
                    rest = rest[size:]
                    self.writing = time.monotonic()
                self.writing = None
                self.in_credit += 1
                send(W, self.sid)
        except (OSError, RuntimeError):
            self.close(notify=True)


def is_reset(sock):
    try:
        if os.name == "nt":
            # Winsock can return zero SO_ERROR on a reset. Peek preserves FIN.
            sock.recv(1, socket.MSG_PEEK)
            return False
        return bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR))
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True


async def check_sockets(listener):
    pressure = -STALL
    while True:
        await asyncio.sleep(0.05 if waiting else 0.25)
        if not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            os._exit(1)
        now = time.monotonic()
        if sum(s.writing is not None and now - s.writing >= 1 for s in streams.values()) >= MAX_STREAMS // 2:
            pressure = now
        cutoff = now - (STALL if now - pressure <= STALL else 300)
        for stream in list(streams.values()):
            if is_reset(stream.sock) or (stream.writing is not None and stream.writing < cutoff):
                stream.close(notify=True)
        if waiting:
            promote()
            draining = any(s.sent_fin or s.got_fin for s in streams.values())
            cutoff = time.monotonic() - (DRAIN_GRACE if draining else SLOT_GRACE)
            for sock, since in list(waiting.items()):
                if since <= cutoff or is_reset(sock):
                    del waiting[sock]
                    sock.close()


def open_stream(sock):
    global last_id
    if last_id == 0xFFFFFFFF:
        os._exit(1)
    if not send(O, last_id + 1):
        return False
    last_id += 1
    Stream(last_id, sock)
    return True


def promote():
    while waiting and len(streams) < MAX_STREAMS:
        sock, since = next(iter(waiting.items()))
        if time.monotonic() - since >= DRAIN_GRACE or is_reset(sock):
            sock.close()
        elif not open_stream(sock):
            return  # Control queue full. Retry the same FIFO head next tick.
        del waiting[sock]


async def accept_clients(listener):
    loop = asyncio.get_running_loop()
    while True:
        try:
            sock, _ = await loop.sock_accept(listener)
        except (ConnectionAbortedError, ConnectionResetError):
            await asyncio.sleep(0.01)
            continue
        except OSError:
            os._exit(1)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        except OSError:
            sock.close()
            await asyncio.sleep(0)
            continue
        if len(waiting) >= MAX_WAITING:
            promote()
        if len(waiting) < MAX_WAITING:
            waiting[sock] = time.monotonic()
            promote()
        else:
            sock.close()
        await asyncio.sleep(0)


async def main(port):
    if not 1024 <= port <= 65535:
        sys.exit("Invalid SSHNet Share port")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # Allow rebind after TIME_WAIT, never share a live listener.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.setblocking(False)
        listener.listen(MAX_STREAMS + MAX_WAITING)
    except OSError as error:
        listener.close()
        busy = error.errno in (errno.EADDRINUSE, 10048)
        write_all(frame(ord("B" if busy else "E"), port))
        return

    lease = Lease()
    send(R, port)
    send(P, 0, lease.challenge)
    loop = asyncio.get_running_loop()
    threading.Thread(target=lease.watch, daemon=True).start()
    threading.Thread(target=write_pipe, args=(loop,), daemon=True).start()
    threading.Thread(target=read_pipe, args=(loop, lease), daemon=True).start()
    await asyncio.gather(accept_clients(listener), check_sockets(listener))


# Explicit accept handles transient resets on Windows.
if __name__ == "__main__":
    if os.name == "nt":
        import msvcrt
        for fd in (0, 1):
            msvcrt.setmode(fd, os.O_BINARY)
    loop = asyncio.SelectorEventLoop()
    try:
        loop.run_until_complete(main(int(sys.argv[1])))
    finally:
        loop.close()
