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

if os.name == "nt":
    import msvcrt

    for fd in (0, 1):
        msvcrt.setmode(fd, os.O_BINARY)

HEADER = struct.Struct("!BII")
MAX_DATA = 16384
WINDOW = 16
MAX_STREAMS = 64
MAX_WAITING = 8
SLOT_GRACE = 0.5
LEASE = 60
INTERVAL = 10
D, W, F, X, A, G, O, P, R = b"DWFXAGOPR"

# Both pipes can stall independently. Never block the TCP event loop on either
# pipe. Bound queued data even if the peer stops draining stdout.
callbacks = threading.BoundedSemaphore(128)
streams = {}
waiting = OrderedDict()
last_id = 0


def frame(kind, sid, data=b""):
    return HEADER.pack(kind, sid, len(data)) + data


class Outbox:
    def __init__(self):
        self.changed = threading.Condition()
        self.urgent = deque()
        self.control = deque()
        self.data = OrderedDict()
        self.credit = WINDOW
        self.burst = 0

    def send(self, kind, sid, payload=b""):
        with self.changed:
            if kind in (P, R):
                self.urgent.append(frame(kind, sid, payload))
            else:
                # Stop admitting new streams if closure notices back up. Keep
                # room for existing streams and their outstanding W/G replies.
                if kind == O and len(self.control) >= MAX_STREAMS * 3:
                    return False
                if len(self.control) >= MAX_STREAMS * (WINDOW + 6):
                    os._exit(1)
                self.control.append((kind, sid))
            self.changed.notify()
            return True

    def grant(self):
        with self.changed:
            if self.credit >= WINDOW:
                os._exit(1)
            self.credit += 1
            self.changed.notify()

    async def submit(self, sid, data):
        # One queued D per stream. Rejoin the tail only after the writer
        # finishes the frame, so FIN cannot pass data even on a slow pipe.
        ready = asyncio.Event()
        with self.changed:
            self.data[sid] = (data, ready)
            self.changed.notify()
        await ready.wait()

    def discard(self, sid, notify):
        with self.changed:
            self.data.pop(sid, None)
            # If O has not gone out, the peer never knew about this stream.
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
                can_send = self.credit and self.data
                if self.control and (not can_send or self.burst < WINDOW):
                    self.burst += 1
                    return frame(*self.control.popleft()), None
                if can_send:
                    sid = next(iter(self.data))
                    # O must be serialized before the first D.
                    if (O, sid) in self.control:
                        return frame(*self.control.popleft()), None
                    self.burst = 0
                    self.credit -= 1
                    data, ready = self.data.pop(sid)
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
        # This process owns the listener and every accepted socket. Direct exit
        # releases them even if an SSH pipe is stuck, without signalling sshd.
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
                # Return the pipe slot even for a reset stream. Per-stream
                # credit is separate and returned only after a TCP write.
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
    def __init__(self, sid, sock):
        self.sid = sid
        self.sock = sock
        self.loop = asyncio.get_running_loop()
        self.out_credit = asyncio.Semaphore(WINDOW)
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
        if not clean:
            outbox.discard(self.sid, notify)
        for task in self.tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self.loop.remove_reader(self.sock)
        self.loop.remove_writer(self.sock)
        self.sock.close()
        if waiting:
            sock, expiry = waiting.popitem(last=False)
            expiry.cancel()
            open_stream(sock)

    def finish_if_drained(self):
        if self.sent_fin and self.applied_fin and not self.unacked:
            self.close(clean=True)

    def receive(self, kind, data):
        if kind == X:
            self.close()
        elif kind == W and self.unacked:
            self.unacked -= 1
            self.out_credit.release()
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
                await self.out_credit.acquire()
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
                await self.loop.sock_sendall(self.sock, data)
                self.in_credit += 1
                send(W, self.sid)
        except (OSError, RuntimeError):
            self.close(notify=True)


async def check_sockets(listener):
    # A blocked send, an exhausted window or an already received FIN can
    # leave no pending TCP read to notice a reset.
    while True:
        await asyncio.sleep(0.25)
        if not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            os._exit(1)
        for stream in list(streams.values()):
            try:
                if os.name == "nt":
                    # Winsock may report SO_ERROR=0 even after a reset. Peek
                    # without consuming buffered data or treating FIN as RST.
                    stream.sock.recv(1, socket.MSG_PEEK)
                    continue
                if not stream.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                    continue
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                pass
            stream.close(notify=True)


def open_stream(sock):
    global last_id
    if last_id == 0xFFFFFFFF:
        os._exit(1)
    if send(O, last_id + 1):
        last_id += 1
        Stream(last_id, sock)
    else:
        sock.close()


def expire_waiter(sock):
    if waiting.pop(sock, None) is not None:
        sock.close()


async def accept_clients(listener):
    loop = asyncio.get_running_loop()
    while True:
        try:
            sock, _ = await loop.sock_accept(listener)
        except (ConnectionAbortedError, ConnectionResetError):
            await asyncio.sleep(0.01)
            continue
        except OSError:
            # A dead listener must not continue to issue healthy heartbeats.
            os._exit(1)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            sock.close()
            await asyncio.sleep(0)
            continue
        if len(streams) < MAX_STREAMS:
            open_stream(sock)
        elif len(waiting) < MAX_WAITING:
            # Briefly absorb a burst while a previous FIN is in flight. No
            # reader, task or SSH stream is allocated until a slot is free.
            waiting[sock] = loop.call_later(SLOT_GRACE, expire_waiter, sock)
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
        listener.listen(MAX_STREAMS)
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


# Explicit accept keeps transient resets from disabling Windows Proactor
# listeners. Only sockets use the selector; pipes have their own threads.
loop = asyncio.SelectorEventLoop()
try:
    loop.run_until_complete(main(int(sys.argv[1])))
finally:
    loop.close()
