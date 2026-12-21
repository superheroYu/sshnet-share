"""Run with python -I -B tests/ssh_lease_helper.py [--timeout]. Loopback only."""

import argparse
import base64
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading
from time import monotonic, sleep


HOST = "127.0.0.1"
HELPER = Path(__file__).resolve().parents[1] / "src-tauri" / "src" / "lease_helper.py"
HEADER = struct.Struct("!cII")


def require(ok, message):
    if not ok:
        raise AssertionError(message)


class Peer:
    def __init__(self, process, port):
        self.process = process
        self.port = port

    def send(self, kind, sid, data=b""):
        pipe = self.process.stdin
        pipe.write(HEADER.pack(kind, sid, len(data)) + data)
        pipe.flush()

    def read(self):
        pipe = self.process.stdout
        header = pipe.read(HEADER.size)
        require(len(header) == HEADER.size, "Unexpected helper EOF")
        kind, sid, size = HEADER.unpack(header)
        valid = 1 <= size <= 16384 if kind == b"D" else size == (16 if kind == b"P" else 0)
        require(valid, f"Invalid {kind!r} payload size {size}")
        data = pipe.read(size)
        require(len(data) == size, "Truncated payload")
        return kind, sid, data

    def expect(self, kind, sid):
        actual, stream, data = self.read()
        require((actual, stream) == (kind, sid), f"Expected {kind}/{sid}, got {actual}/{stream}")
        if kind == b"D":
            self.send(b"G", 0)
        return data

    def connect(self, sid):
        sock = socket.create_connection((HOST, self.port), timeout=4)
        self.expect(b"O", sid)
        return sock


@contextmanager
def helper(port=None, *, busy=False, timeout=15, fail_accept=False):
    if port is None:
        with socket.socket() as probe:
            probe.bind((HOST, 0))
            port = probe.getsockname()[1]
    source = base64.b64encode(HELPER.read_bytes()).decode("ascii")
    command = f'import base64;exec(base64.b64decode("{source}"))'
    if fail_accept:
        # Inject one fatal listener error inside the disposable test process.
        # Only fail after a TCP connection has arrived, after the R/P handshake.
        command = """
import errno, socket, sys
accept = socket.socket.accept
def broken(listener):
    if listener.getsockname() != ("127.0.0.1", int(sys.argv[1])):
        return accept(listener)  # Windows asyncio uses a loopback socketpair.
    client, _ = accept(listener)
    client.close()
    raise OSError(errno.ENOTSOCK, "simulated listener failure")
socket.socket.accept = broken
""" + command
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-u", "-c", command, str(port)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as process:
        # A bad helper must not leave a test waiting forever on a pipe read.
        guard = threading.Timer(timeout, process.kill)
        guard.start()
        try:
            peer = Peer(process, port)
            peer.expect(b"B" if busy else b"R", port)
            if busy:
                process.wait(3)
            else:
                peer.challenge = peer.expect(b"P", 0)
            yield peer
        finally:
            guard.cancel()
            if process.poll() is None:
                process.kill()
            process.wait(3)


def check_streams():
    with helper() as peer:
        with helper(peer.port, busy=True):
            pass
        with peer.connect(1) as slow, peer.connect(2) as fast:
            slow.sendall(b"s" * (24 * 16384))
            for _ in range(16):
                peer.expect(b"D", 1)
            # No credit on stream 1. The next frame must come from stream 2.
            fast.sendall(b"!")
            require(peer.expect(b"D", 2) == b"!", "Backpressure crossed streams")
            peer.send(b"W", 2)
            peer.send(b"W", 1)
            peer.expect(b"D", 1)
            peer.send(b"X", 1)
            peer.send(b"D", 1, b"late")
            peer.expect(b"G", 0)
            fast.shutdown(socket.SHUT_WR)
            peer.expect(b"F", 2)
            payload = bytes(range(256)) * 64
            peer.send(b"D", 2, payload)
            peer.send(b"F", 2)
            peer.expect(b"G", 0)
            peer.expect(b"W", 2)
            with fast.makefile("rb") as incoming:
                require(incoming.read() == payload, "Lost data after half-close")
        with peer.connect(3) as sock:
            peer.send(b"F", 3)
            require(sock.recv(1) == b"", "TCP peer missed FIN")
            sock.sendall(b"?")
            require(peer.expect(b"D", 3) == b"?", "Reverse half-close failed")
            peer.send(b"W", 3)
            peer.send(b"W", 3)  # No outstanding data to acknowledge.
            peer.expect(b"X", 3)
        peer.process.stdin.close()
        require(peer.process.wait(3) == 0, "Did not exit cleanly on stdin EOF")
        with helper(peer.port):
            pass
    print("PASS exclusive listener, flow control, FIN, X, EOF and rebind")


def check_global_window():
    with helper() as peer, ExitStack() as clients:
        first, second, fast = [clients.enter_context(peer.connect(i)) for i in range(1, 4)]
        first.sendall(b"a" * (24 * 16384))
        # Return W but withhold G. No D can pass after the 16th frame.
        for _ in range(16):
            kind, sid, _ = peer.read()
            require((kind, sid) == (b"D", 1), "Missing data in the initial window")
            peer.send(b"W", 1)
        second.sendall(b"b" * 32768)
        fast.sendall(b"!")
        fast.shutdown(socket.SHUT_WR)
        sleep(0.15)
        # G, W and O are independent of the global send window.
        with peer.connect(4) as control:
            peer.send(b"D", 4, b"?")
            peer.expect(b"G", 0)
            peer.expect(b"W", 4)
            require(control.recv(1) == b"?", "Control path blocked")
            seen = set()
            for _ in range(3):
                peer.send(b"G", 0)
                kind, sid, data = peer.read()
                require(kind == b"D" and sid not in seen, "Unfair data queue or premature FIN")
                seen.add(sid)
                if sid == 3:
                    require(data == b"!", "Small payload corrupted")
                    peer.expect(b"F", 3)
            require(seen == {1, 2, 3}, "One stream took another stream's turn")
    print("PASS independent G/W windows, fair dispatch and FIN ordering")


def reset(sock):
    fmt = "HH" if os.name == "nt" else "ii"
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(fmt, 1, 0))
    sock.close()


def check_resets():
    with helper(timeout=25) as peer:
        stalled = peer.connect(1)
        stalled.sendall(b"x" * (17 * 16384))
        for _ in range(16):
            peer.expect(b"D", 1)
        sleep(0.4)  # Leave the stream waiting for W, with no pending TCP read.
        reset(stalled)
        start = monotonic()
        peer.expect(b"X", 1)
        require(monotonic() - start < 3, "Reset did not cancel the stalled stream")

        with peer.connect(2) as live:
            for index in range(300):
                reset(socket.create_connection((HOST, peer.port), timeout=4))
                if index % 20 == 19:
                    sleep(0.01)
            sleep(0.4)
            live.sendall(b"!")
            # An O followed by X can disappear if neither was on the wire.
            while True:
                kind, sid, data = peer.read()
                if kind == b"D":
                    require(sid == 2 and data == b"!", "Reset storm affected a live stream")
                    peer.send(b"G", 0)
                    peer.send(b"W", 2)
                    break
                require(kind in (b"O", b"X", b"F") and sid > 2, "Unexpected reset traffic")
            with socket.create_connection((HOST, peer.port), timeout=4) as new:
                new.sendall(b"?")
                while True:
                    kind, sid, data = peer.read()
                    if kind == b"D":
                        require(sid > 2 and data == b"?", "Listener did not recover")
                        break
                    require(kind in (b"O", b"X", b"F") and sid > 2, "Invalid stream reuse")
    with helper(fail_accept=True) as peer:
        with socket.create_connection((HOST, peer.port), timeout=4):
            require(peer.process.wait(3) != 0, "Dead listener kept renewing its lease")
        with helper(peer.port):
            pass
    print("PASS stalled RST, 300 rapid resets, live and new streams, fatal listener cleanup")


def check_capacity():
    with helper() as peer, ExitStack() as clients:
        for sid in range(1, 65):
            clients.enter_context(peer.connect(sid))
        # A brief overload is queued rather than forcing a client to reconnect.
        queued = clients.enter_context(socket.create_connection((HOST, peer.port), timeout=4))
        queued.sendall(b"waiting")
        sleep(.08)
        peer.send(b"X", 64)
        peer.expect(b"O", 65)
        require(peer.expect(b"D", 65) == b"waiting", "Queued connection was not promoted")
        peer.send(b"W", 65)
        start = monotonic()
        with socket.create_connection((HOST, peer.port), timeout=4) as extra:
            try:
                require(not extra.recv(1), "Unexpected data on excess connection")
            except ConnectionResetError:
                pass
        require(.4 <= monotonic() - start < 3, "Excess connection did not get a bounded wait")
        peer.send(b"W", 1)
        peer.expect(b"X", 1)
        with peer.connect(66):
            pass
        peer.send(b"D", 66, b"")  # Invalid frame length must end the helper.
        require(peer.process.wait(3) != 0, "Invalid frame accepted")
    print("PASS 64-stream limit, queued promotion, bounded wait, slot reuse and malformed frame rejection")


def check_timeout():
    with helper(timeout=85) as peer, ExitStack() as clients:
        sleep(3)
        peer.send(b"A", 0, peer.challenge)
        renewed = monotonic()
        # Fill stdout, withholding both G and W. Once output resumes, the
        # challenge must not sit behind the entire 8 x 16-frame stream backlog.
        sockets = [clients.enter_context(peer.connect(i)) for i in range(1, 9)]
        for sock in sockets:
            sock.sendall(b"x" * (16 * 16384))
        sleep(11)
        for queued in range(17):
            kind, sid, fresh = peer.read()
            if kind == b"P":
                require(sid == 0 and fresh != peer.challenge, "Invalid or reused challenge")
                break
            require(kind == b"D", "Unexpected backlog frame")
        else:
            raise AssertionError("Heartbeat starved behind data")
        require(monotonic() - renewed <= 16, "Heartbeat delayed while the pipe was stalled")
        for _ in range(queued):
            peer.send(b"G", 0)
        # Block stdout again, leaving stdin and TCP open. Invalid replies,
        # old challenges and ordinary data must not count as a lease renewal.
        wrong = bytes(b ^ 255 for b in fresh)
        while monotonic() - renewed < 55:
            peer.send(b"A", 0, peer.challenge)
            peer.send(b"A", 0, wrong)
            peer.send(b"D", 1, b"data")
            sleep(5)
        peer.process.wait(10)
        elapsed = monotonic() - renewed
        require(59 <= elapsed <= 65, f"Unexpected lease duration {elapsed:.2f}s")
        with helper(peer.port):
            pass
    print(f"PASS ping after {queued} data frames, expired after {elapsed:.2f}s "
          "with blocked stdout and stale ACKs, port reused")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", action="store_true", help="also test the real 60-second lease")
    args = parser.parse_args()
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        sys.exit("Run this loopback check as an ordinary user")
    print(sys.platform, sys.version.split()[0], flush=True)
    check_streams()
    check_global_window()
    check_capacity()
    check_resets()
    if args.timeout:
        check_timeout()
