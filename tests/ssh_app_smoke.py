"""Exercise a uniquely identified, isolated Tauri build. See run_ssh_app_smoke.py."""

import argparse
import asyncio
from collections import deque
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
from time import monotonic

import asyncssh

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ssh_loopback as loop


def fresh_config(exe, identifier, folder):
    if not re.fullmatch(r"com\.sshnet\.loopback\.[0-9a-f]{12,32}", identifier):
        sys.exit("Expected a fresh com.sshnet.loopback.<random hex> identifier")
    # Reject accidental use of the installed desktop client.
    markers = (identifier, "-F NUL -o IdentityAgent=none -o IdentitiesOnly=yes "
               "-o GlobalKnownHostsFile=none -o ForwardAgent=no")
    image = exe.read_bytes()
    if any(marker.encode() not in image for marker in markers):
        sys.exit("The executable is missing the matching identifier or SSH isolation flags")
    # Tauri resolves Windows known folders beneath the child's USERPROFILE.
    # These directories must exist before the first call to SHGetKnownFolderPath.
    config = folder / "AppData" / "Roaming" / identifier
    config.mkdir(parents=True, exist_ok=False)
    (folder / "AppData" / "Local").mkdir()
    return config


def seed(config, folder, ssh_port, proxy_port, forward_port):
    profile = dict(id="default", name="Local smoke test", authMethod="key",
                   sshHost=loop.HOST, sshPort=ssh_port, sshUser=loop.USER, privateKeyPath="client",
                   localProxyHost=loop.HOST, localProxyPort=proxy_port, localProxyProtocol="http",
                   remoteBindHost=loop.HOST, remoteProxyPort=forward_port, connectTimeoutSeconds=5,
                   reconnectEnabled=True, reconnectIntervalSeconds=3)
    (config / "profiles.json").write_text(json.dumps([profile]), encoding="utf-8")
    (config / "resume.json").write_text('["default"]', encoding="utf-8")
    shutil.copyfile(folder / "known_hosts", config / "known_hosts")


async def exercise(command, folder, config):
    server_key, public_key = loop.prepare_keys(folder)
    listener = loop.listen(0)
    port = listener.getsockname()[1]
    start = monotonic()
    requests = []
    accepted = []
    proxy_probes = 0
    bad_handshake = False

    def report(event):
        print(f"[app] {port} {event} at {monotonic() - start:.2f}s", flush=True)

    async def proxy(reader, writer):
        nonlocal proxy_probes
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            if request.startswith(b"CONNECT "):
                proxy_probes += 1
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
            pass  # The first TCP reachability probe sends no data.
        finally:
            writer.close()

    def connected(conn):
        nonlocal bad_handshake
        if bad_handshake:
            # Present an unsupported version before AsyncSSH sends its normal banner.
            bad_handshake = False
            conn._transport.write(b"SSH-1.5-loopback-test\r\n")
            report("sent unsupported SSH version")

    def forward(conn, host, requested):
        nonlocal listener
        if (host, requested) != (loop.HOST, port):
            raise RuntimeError("Unexpected forwarding address")
        requests.append(monotonic())
        try:
            listener = loop.listen(port)
        except OSError as error:
            if error.winerror not in (10013, 10048) or listener.fileno() == -1:
                raise
            report("busy")
            if len(requests) == 4:
                listener.close()
            return False
        report("listening")
        accepted.append(conn)
        return asyncssh.SSHListener()

    async def confirmed(child, count, previous=0):
        deadline = monotonic() + (45 if count == 1 else 25)
        while monotonic() < deadline:
            if child.poll() is not None:
                raise RuntimeError(f"Test app exited early with code {child.returncode}")
            if len(accepted) == count:
                profiles = json.loads((config / "profiles.json").read_bytes())
                stamp = profiles[0].get("lastConnectedAt") or 0
                if stamp > previous:
                    resume = json.loads((config / "resume.json").read_bytes())
                    if resume != ["default"] or accepted[-1].is_closed():
                        raise RuntimeError("The active tunnel was not retained for restart")
                    return stamp
            await asyncio.sleep(.1)
        raise TimeoutError(f"App did not confirm tunnel #{count} after {len(requests)} requests")

    try:
        async with (
            await asyncio.start_server(proxy, loop.HOST, 0) as http,
            await loop.ssh_service(server_key, public_key, forward, connected) as ssh,
        ):
            seed(config, folder, ssh.get_port(), http.sockets[0].getsockname()[1], port)
            with loop.isolated_child(command, folder) as app:
                stamp = await confirmed(app, 1)
                gaps = [b - a for a, b in zip(requests, requests[1:])]
                if len(gaps) != 4 or any(not expected - .2 <= gap <= expected + 2.5
                                         for gap, expected in zip(gaps, (3, 3, 3, 6))):
                    raise RuntimeError(f"Unexpected retry intervals: {gaps}")
                report("disconnect")
                listener.close()
                bad_handshake = True
                accepted[-1].abort()
                stamp = await confirmed(app, 2, stamp)
                report("terminating test app")
            await asyncio.wait_for(accepted[-1].wait_closed(), 5)
            listener.close()
            # Reuse the files as written by the first app. Never reseed on restart.
            bad_handshake = True
            report("restarting test app")
            with loop.isolated_child(command, folder) as app:
                await confirmed(app, 3, stamp)
                if bad_handshake or len(requests) != 7 or proxy_probes < 9:
                    raise RuntimeError("Incomplete retry, proxy probe or restart sequence")
                report("restart confirmed")
    except (TimeoutError, RuntimeError):
        log = config / "logs" / "current.jsonl"
        if log.is_file() and log.resolve() == log:
            with log.open(encoding="utf-8", errors="replace") as entries:
                for entry in deque(entries, maxlen=8):
                    print(entry.rstrip(), file=sys.stderr)
        raise
    finally:
        listener.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--identifier", required=True)
    args = parser.parse_args()
    exe = args.exe.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="sshnet_app_") as temp:
        directory = fresh_config(exe, args.identifier, Path(temp))
        asyncio.run(exercise([str(exe), "--sshnet-startup"], Path(temp), directory))
