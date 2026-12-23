"""Bounded upload client launched only by the R5 block/kill fixture."""

import os
import select
import socket
import sys
import time
from contextlib import ExitStack

import psutil


def main():
    if sys.platform != "win32" or len(sys.argv) != 4:
        sys.exit("Use flow_app.py block --dir up --mode kill on Windows")
    port, count, helper_pid = map(int, sys.argv[1:])
    if not (1 <= count <= 64 and 1024 <= port <= 65535):
        sys.exit("Invalid fixture dimensions")
    helper = psutil.Process(helper_pid)
    parent = psutil.Process(os.getppid())
    if (helper.ppid() != parent.pid or not any(arg.endswith("flow_app.py") for arg in parent.cmdline())
            or not any(c.status == psutil.CONN_LISTEN and c.laddr.ip == "127.0.0.1"
                       and c.laddr.port == port for c in helper.net_connections(kind="tcp4"))):
        sys.exit("Expected the caller's own test helper")
    with ExitStack() as stack:
        socks = []
        for _ in range(count):
            if not helper.is_running() or not parent.is_running():
                sys.exit("Fixture ended before connection")
            sock = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=10))
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
            sock.sendall(b"CONNECT stall.test:1 HTTP/1.1\r\n\r\n")
            head = bytearray()
            while not head.endswith(b"\r\n\r\n"):
                byte = sock.recv(1)
                if not byte or len(head) >= 1024:
                    sys.exit("Invalid fixture CONNECT response")
                head.extend(byte)
            if not head.startswith(b"HTTP/1.1 200"):
                sys.exit("Fixture rejected CONNECT")
            sock.setblocking(False)
            socks.append(sock)
        print("CONNECTED", flush=True)
        block = bytes(65536)
        last = time.monotonic()
        deadline = last + 75
        blocked = False
        while time.monotonic() < deadline and parent.is_running() and helper.is_running():
            _, writable, _ = select.select([], socks, [], .5)
            for sock in writable:
                try:
                    if sock.send(block):
                        last = time.monotonic()
                except BlockingIOError:
                    pass
            if not blocked and time.monotonic() - last > 2:
                print("BLOCKED", flush=True)
                blocked = True
            if blocked:
                time.sleep(.5)
    sys.exit("Fixture timed out or parent exited before the controlled stop")


if __name__ == "__main__":
    main()
