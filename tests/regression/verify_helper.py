"""Independent helper checks. Only the product helper and local loopback sockets."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack, suppress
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

HOST = "127.0.0.1"
HEADER = struct.Struct("!cII")
HELPER = Path(__file__).resolve().parents[2] / "src-tauri" / "src" / "lease_helper.py"
LINGER = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def read_frame(proc):
    header = proc.stdout.read(HEADER.size)
    require(len(header) == HEADER.size, f"Unexpected EOF, helper exit code {proc.poll()}")
    kind, sid, size = HEADER.unpack(header)
    require(size <= 16384, f"Invalid frame length {size}")
    payload = proc.stdout.read(size)
    require(len(payload) == size, "Truncated payload")
    if kind == b"D":
        require(sid and size, "Invalid data frame")
        send(proc, b"G", 0)  # Pipe credit is independent of the per-stream TCP window.
    elif kind == b"P":
        require(not sid and size == 16, "Invalid ping")
        send(proc, b"A", 0, payload)
    else:
        require(size == 0 and (sid == 0) == (kind == b"G"), f"Invalid {kind!r} control frame")
    return kind, sid, payload


def send(proc, kind, sid, data=b""):
    proc.stdin.write(HEADER.pack(kind, sid, len(data)) + data)
    proc.stdin.flush()


@contextmanager
def helper_process(helper, timeout):
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        port = probe.getsockname()[1]
    source = base64.b64encode(helper.read_bytes()).decode("ascii")
    code = f'import base64;exec(base64.b64decode("{source}"))'
    with tempfile.TemporaryDirectory(prefix="sshnet_regression_helper_") as home:
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "SystemDrive") if key in os.environ}
        env.update({key: home for key in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "APPDATA", "LOCALAPPDATA")})
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-u", "-c", code, str(port)], cwd=home, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as proc:
            guard = threading.Timer(timeout, proc.kill)
            guard.start()
            try:
                require(read_frame(proc) == (b"R", port, b""), "Missing listener confirmation")
                require(read_frame(proc)[0] == b"P", "Missing initial ping")
                yield proc, port
            finally:
                guard.cancel()
                if proc.poll() is None:
                    proc.kill()
                proc.wait(5)


def resets(port, count, deadline, *, after_accept=False):
    for index in range(count):
        require(monotonic() < deadline, f"Listener stalled after {index}/{count} resets")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(3)
            sock.connect((HOST, port))
            if after_accept:
                # Exercise teardown of accepted sockets as well as just the
                # kernel backlog. Tight bursts can spend most of a Windows
                # lease in SYN retransmission without reaching the helper.
                sleep(.001)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER)
        # Pace batches below the 64-entry listen backlog on slower Windows hosts.
        if (index + 1) % 32 == 0:
            sleep(.01)


def churn(helper):
    # Stop reading stdout and exercise resets before the original 60s lease expires.
    with helper_process(helper, 55) as (proc, port), ExitStack() as clients:
        begin = monotonic()
        for _ in range(8):
            sock = clients.enter_context(socket.create_connection((HOST, port), timeout=4))
            sock.sendall(b"x" * (16 * 16384))
        sleep(1)
        # Keep the original 6000 resets inside one lease even on Windows
        # machines where establishing a single socket takes several ms.
        with ThreadPoolExecutor(max_workers=4) as workers:
            pending = [workers.submit(resets, port, 1500, begin + 45, after_accept=True) for _ in range(4)]
            for task in pending:
                task.result()
        sleep(1)
        require(proc.poll() is None, f"Helper exited early under reset churn: {proc.returncode}")
        print(f"PASS churn: 6000 abortive closes with blocked stdout in {monotonic() - begin:.2f}s")


def listener(helper):
    # A TCP connect can sit in the kernel backlog even after the accept loop dies.
    # Require actual traffic through the helper in both directions.
    with helper_process(helper, 30) as (proc, port):
        resets(port, 300, monotonic() + 15)
        sleep(1)
        with socket.create_connection((HOST, port), timeout=5) as sock:
            token = os.urandom(64)
            sock.sendall(token)
            received = bytearray()
            while len(received) < len(token):
                kind, sid, data = read_frame(proc)
                if kind == b"D":
                    send(proc, b"W", sid)
                    received.extend(data)
            require(received == token, "Upload after resets corrupted")
            stream = sid
            # Use at most one of the 16 slots in each independent window. Require
            # both acknowledgements before sending the next frame, for two windows.
            with sock.makefile("rb") as reader:
                for _ in range(32):
                    payload = os.urandom(127)
                    send(proc, b"D", stream, payload)
                    require(reader.read(len(payload)) == payload, "Response after resets corrupted")
                    waiting = {(b"G", 0), (b"W", stream)}
                    while waiting:
                        kind, sid, _ = read_frame(proc)
                        if kind == b"P" or (sid != stream and kind in (b"O", b"F", b"X")):
                            continue
                        require((kind, sid) in waiting, f"Unexpected credit {kind!r} {sid}")
                        waiting.remove((kind, sid))
        print("PASS listener: 300 resets, bidirectional payload and 32 pairs of W/G acknowledgements")


def starve(helper, streams, rate, duration):
    """Upload concurrently while a single peer limits its stdout reads to RATE."""
    with helper_process(helper, duration + 95) as (proc, port), ExitStack() as clients:
        sockets = {}
        for sid in range(1, streams + 1):
            sock = clients.enter_context(socket.create_connection((HOST, port), timeout=4))
            sock.settimeout(None)
            require(read_frame(proc) == (b"O", sid, b""), f"Missing opening for stream {sid}")
            sockets[sid] = sock
        stop = threading.Event()

        def feed(stream, client):
            rng = random.Random(stream)
            with suppress(OSError):
                while not stop.is_set():
                    client.sendall(rng.getrandbits(65536 * 8).to_bytes(65536, "little"))

        threads = [threading.Thread(target=feed, args=item, daemon=True) for item in sockets.items()]
        rng = {sid: random.Random(sid) for sid in sockets}
        expected = {sid: bytearray() for sid in sockets}
        counts = dict.fromkeys(sockets, 0)
        first = dict.fromkeys(sockets, 0.)
        last = first.copy()
        start = last_ack = budget = monotonic()
        pings = 0
        for thread in threads:
            thread.start()
        try:
            while not all(first.values()) or min(last.values()) - max(first.values()) < duration:
                kind, sid, data = read_frame(proc)
                now = monotonic()
                require(now - last_ack < 60, "Heartbeat missed under sustained load")
                require(all(now - (stamp or start) < 30 for stamp in last.values()),
                        f"Starved stream: {counts}")
                if kind == b"D":
                    send(proc, b"W", sid)
                    pending = expected[sid]
                    if len(pending) < len(data):
                        pending.extend(rng[sid].getrandbits(65536 * 8).to_bytes(65536, "little"))
                    require(pending[:len(data)] == data, f"Bad payload for {sid} at {counts[sid]}")
                    del pending[:len(data)]
                    counts[sid] += len(data)
                    first[sid] = first[sid] or now
                    last[sid] = now
                elif kind == b"P":
                    pings += 1
                    print(f"  ping {pings} at {now - start:.2f}s, gap {now - last_ack:.2f}s", flush=True)
                    last_ack = now
                else:
                    raise RuntimeError(f"Unexpected {kind!r} on {sid} during upload")
                budget += (HEADER.size + len(data)) / rate
                sleep(max(0, budget - monotonic()))
            elapsed = monotonic() - start
            speed = sum(counts.values()) / elapsed
            require(.8 * rate <= speed <= 1.05 * rate, f"Incorrect effective byte rate: {speed}")
            require(min(counts.values()) >= .25 * rate * duration / streams, f"Uneven transfer: {counts}")
            require(pings >= 2 and proc.poll() is None, "Lost the lease during a working transfer")
            print(f"PASS starve: {min(last.values()) - max(first.values()):.2f}s on all streams, "
                  f"{speed / 1024:.2f} KiB/s, verified bytes {counts}")
        finally:
            stop.set()
            for sock in sockets.values():
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
            for thread in threads:
                thread.join(1)


if __name__ == "__main__":
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        sys.exit("Run as an ordinary user")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("churn", "starve", "listener"))
    parser.add_argument("--helper", type=Path, default=HELPER)
    parser.add_argument("--streams", type=int, default=8)
    parser.add_argument("--rate", type=int, default=32768)
    parser.add_argument("--duration", type=int, default=120)
    args = parser.parse_args()
    if not 1 <= args.streams <= 64 or args.rate <= 0 or args.duration < 120:
        parser.error("Use 1..64 streams, a positive byte rate and duration >= 120 seconds")
    print(sys.platform, sys.version.split()[0], args.mode, flush=True)
    if args.mode == "starve":
        starve(args.helper, args.streams, args.rate, args.duration)
    elif args.mode == "churn":
        churn(args.helper)
    else:
        listener(args.helper)
