"""Short-lived loopback-only replacement listener for proxyx.py."""

import os
import socket
import sys
import time

import psutil


def main():
    if sys.platform != "win32" or len(sys.argv) != 2:
        sys.exit("Use proxyx.py start")
    port = int(sys.argv[1])
    parent = psutil.Process(os.getppid())
    if not 1024 <= port <= 65535 or not any(a.endswith("proxyx.py") for a in parent.cmdline()):
        sys.exit("Unrecognized fixture")
    body = b"<h1>private local web service</h1>"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(8)
        listener.settimeout(1)
        print("READY", flush=True)
        deadline = time.monotonic() + 80
        while time.monotonic() < deadline and parent.is_running():
            try:
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(3)
                    data = peer.recv(1024)
                    if data.startswith(b"GET"):
                        # The parent monitors this private marker even if no reply was delivered.
                        with open("replacement-get.flag", "wb") as marker:
                            marker.write(b"unexpected request")
                    if data:
                        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
            except (TimeoutError, ConnectionError):
                continue


if __name__ == "__main__":
    main()
