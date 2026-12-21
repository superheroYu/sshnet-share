"""Local design experiment only. The desktop client does not run this code."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import sys

import asyncssh

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ssh_loopback import HOST, USER, listen


async def demo():
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    with listen(0) as existing:
        port = existing.getsockname()[1]

    class Server(asyncssh.SSHServer):
        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return username == USER and key == client_key.convert_to_public()

    async def helper(process):
        # The mock SSH server dispatches a fixed operation. No shell or PID lookup.
        if process.command != "lease-demo":
            process.exit(1)
            return
        try:
            listener = listen(port)
        except OSError as exc:
            if exc.winerror not in (10013, 10048):
                raise
            process.stdout.write("busy\n")
            process.exit(2)
            return
        # Only this task can release its own socket. A challenge can be answered
        # once, on this session channel. No queue of old heartbeats can renew it.
        with listener:
            while True:
                challenge = secrets.token_hex(16) + "\n"
                process.stdout.write(challenge)
                try:
                    answer = await asyncio.wait_for(process.stdin.readline(), timeout=1.5)
                except TimeoutError:
                    break
                if answer != challenge:
                    break
        process.exit(0)

    @asynccontextmanager
    async def device(server):
        async with asyncssh.connect(
            HOST, port=server.get_port(), username=USER, config=None, agent_path=None,
            client_keys=[client_key], known_hosts=([host_key.convert_to_public()], [], []),
        ) as connection:
            yield connection

    async def check_busy(device):
        result = await device.run("lease-demo")
        if result.exit_status != 2 or result.stdout != "busy\n":
            raise RuntimeError("A second device obtained the live listener")

    async def acquire(device):
        process = await device.create_process("lease-demo")
        first = await process.stdout.readline()
        if not first or first == "busy\n":
            raise RuntimeError("Expected a free port")
        process.stdin.write(first)
        second = await process.stdout.readline()
        if not second or second == first:
            raise RuntimeError("The lease did not renew")
        return process

    async with (
        asyncio.timeout(12),
        await asyncssh.create_server(
            Server, HOST, 0, config=None, server_host_keys=[host_key],
            gss_host=None, rdns_lookup=False, agent_forwarding=False, process_factory=helper,
        ) as server,
        device(server) as first,
        device(server) as second,
    ):
        lease = await acquire(first)
        await check_busy(second)
        print(f"[lease] {port} the second device could not take the active port")
        # Leave the first SSH transport open, but stop renewing the listener.
        result = await lease.wait()
        if result.exit_status != 0 or first.is_closed():
            raise RuntimeError("Expected the helper alone to exit")
        new_lease = await acquire(second)
        await check_busy(first)
        print(f"[lease] {port} released after expiry, new owner protected from old device")
        new_lease.stdin.write_eof()
        await new_lease.wait()
        with listen(port):
            await check_busy(first)
            print(f"[lease] {port} unrelated listener remained untouched")


if __name__ == "__main__":
    asyncio.run(demo())
