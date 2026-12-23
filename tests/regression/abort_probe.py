"""Product-independent socket check (loopback only, one ephemeral port, a few seconds).

Question: on Windows, does asyncio's transport.abort() after SO_LINGER(1, 0) reach a non-reading
peer as a reset, the way a raw socket close() with SO_LINGER(1, 0) does?  The peer checks exactly
like lease_helper.py is_reset(): recv(1, MSG_PEEK) on a non-blocking socket."""
import asyncio
import socket
import struct
import sys


def peek(sock):
    try:
        data = sock.recv(1, socket.MSG_PEEK)
        return f"peek returned {len(data)} byte(s) -> is_reset() would say False"
    except (BlockingIOError, InterruptedError):
        return "peek would block -> is_reset() would say False"
    except OSError as error:
        return f"peek raised {type(error).__name__} winerror={getattr(error, 'winerror', None)} -> is_reset() would say True"


async def main():
    loop = asyncio.get_running_loop()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.setblocking(False)
    port = listener.getsockname()[1]
    print(sys.version.split()[0], "port", port)
    for mode in ("raw close with SO_LINGER(1,0)", "asyncio abort() with SO_LINGER(1,0)", "asyncio abort() only", "raw close only"):
        if mode.startswith("raw"):
            client = socket.socket()
            client.setblocking(False)
            await loop.sock_connect(client, ("127.0.0.1", port))
            peer, _ = await loop.sock_accept(listener)
            peer.setblocking(False)
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
            task = asyncio.create_task(loop.sock_sendall(client, bytes(8 << 20)))
            await asyncio.sleep(1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if "LINGER" in mode:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
            client.close()
        else:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            peer, _ = await loop.sock_accept(listener)
            peer.setblocking(False)
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
            writer.write(bytes(8 << 20))
            await asyncio.sleep(1)
            if "LINGER" in mode:
                writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
            writer.transport.abort()
        for wait in (0.5, 3):
            await asyncio.sleep(wait)
            print(f"{mode:40s} +{wait}s: {peek(peer)}")
        peer.close()
    listener.close()


if __name__ == "__main__":
    if sys.platform != "win32":
        sys.exit("This observation uses Winsock SO_LINGER semantics")
    asyncio.run(asyncio.wait_for(main(), timeout=35))
