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
from unittest.mock import Mock

import asyncssh
import pywintypes
import win32con
import win32file

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ssh_loopback as loop


def check_live_json():
    path = Mock()
    path.read_bytes.side_effect = [PermissionError(), FileNotFoundError(), b'[{"id":"ok"}]']
    assert loop.read_live_json(path) == [{"id": "ok"}]
    assert path.read_bytes.call_count == 3
    for failure, expected in [(PermissionError(), PermissionError), ([b"{", b"[]"], json.JSONDecodeError)]:
        path = Mock()
        path.read_bytes.side_effect = failure
        try:
            loop.read_live_json(path, timeout=0 if expected is PermissionError else 0.4)
        except expected:
            assert path.read_bytes.call_count == 1
        else:
            raise AssertionError("Live profile reads must fail on persistent or malformed input")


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


def seed(config, folder, key, ssh_port, proxy_port, forward_port):
    profile = dict(id="default", name="Local smoke test", authMethod="key",
                   sshHost=loop.HOST, sshPort=ssh_port, sshUser=loop.USER, privateKeyPath=key,
                   localProxyHost=loop.HOST, localProxyPort=proxy_port, localProxyProtocol="http",
                   remoteBindHost=loop.HOST, remoteProxyPort=forward_port, connectTimeoutSeconds=5,
                   reconnectEnabled=True, reconnectIntervalSeconds=3)
    (config / "profiles.json").write_text(json.dumps([profile]), encoding="utf-8")
    (config / "resume.json").write_text('["default"]', encoding="utf-8")
    shutil.copyfile(folder / "known_hosts", config / "known_hosts")


async def lock_exclusively(path):
    """Block every other reader, like a backup or antivirus tool holding the file."""
    deadline = monotonic() + 5
    while True:
        try:
            return win32file.CreateFile(str(path), win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None)
        except pywintypes.error as error:
            if error.winerror != 32 or monotonic() > deadline:
                raise
            await asyncio.sleep(.02)


async def exercise(command, folder, config, key):
    server_key, public_key = loop.prepare_keys(folder)
    listener = loop.listen(0)
    port = listener.getsockname()[1]
    start = monotonic()
    requests = []
    accepted = []
    proxy_probes = 0
    bad_handshake = False
    app = None

    def report(event):
        print(f"[app] {port} {event} at {monotonic() - start:.2f}s", flush=True)

    async def proxy(reader, writer):
        nonlocal proxy_probes
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            await loop.verify_http_probe(reader, writer, request, app)
            proxy_probes += 1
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
                profiles = loop.read_live_json(config / "profiles.json")
                stamp = profiles[0].get("lastConnectedAt") or 0
                if stamp > previous:
                    resume = loop.read_live_json(config / "resume.json")
                    if resume != ["default"] or accepted[-1].is_closed():
                        raise RuntimeError("The active tunnel was not retained for restart")
                    return stamp
            await asyncio.sleep(.1)
        raise TimeoutError(f"App did not confirm tunnel #{count} after {len(requests)} requests")

    def logged(pattern):
        log = config / "logs" / "current.jsonl"
        return re.findall(pattern, log.read_text(encoding="utf-8", errors="replace"))

    def activity():
        # Any new SSH connection, even one that fails early, clears bad_handshake.
        return len(logged("正在启动 ssh.exe")), proxy_probes, len(accepted), bad_handshake

    async def hold_lock(child, seconds):
        """Outlast several retries. Judge by behavior, so that older builds fail for the right reason."""
        before = activity()
        end = monotonic() + seconds
        while monotonic() < end:
            if child.poll() is not None:
                raise RuntimeError(f"Test app exited early with code {child.returncode}")
            if activity() != before:
                raise RuntimeError("The app started a connection without reading the locked file")
            await asyncio.sleep(.1)

    try:
        async with (
            await asyncio.start_server(proxy, loop.HOST, 0) as http,
            await loop.ssh_service(server_key, public_key, forward, connected) as ssh,
        ):
            seed(config, folder, key, ssh.get_port(), http.sockets[0].getsockname()[1], port)
            with loop.isolated_child(command, folder) as app:
                stamp = await confirmed(app, 1)
                gaps = [b - a for a, b in zip(requests, requests[1:])]
                if len(gaps) != 4 or any(not expected - .2 <= gap <= expected + 2.5
                                         for gap, expected in zip(gaps, (3, 3, 3, 6))):
                    raise RuntimeError(f"Unexpected retry intervals: {gaps}")
                for count, name, cause in ((2, "profiles.json", "已保存的配置"),
                                           (3, "known_hosts", "已保存的密码或 known_hosts")):
                    report(f"disconnect with {name} locked")
                    listener.close()
                    bad_handshake = count == 2
                    lock = await lock_exclusively(config / name)
                    try:
                        accepted[-1].abort()
                        await hold_lock(app, 12)
                    finally:
                        lock.Close()
                    report(f"{name} unlocked")
                    stamp = await confirmed(app, count, stamp)
                    # Each refused retry must count, or the delay would never grow.
                    refused = [tuple(map(int, item)) for item in
                               logged(rf"暂时无法读取{cause}，隧道尚未启动。将在 (\d+) 秒后第 (\d+) 次重试。")]
                    if len(refused) < 2 or any((later[1] - earlier[1], later[0] >= earlier[0]) != (1, True)
                                               for earlier, later in zip(refused, refused[1:])):
                        raise RuntimeError(f"Unexpected retries while {name} was locked: {refused}")
                    report(f"recovered after refused retries (delay, attempt) {refused}")
                report("terminating test app")
            await asyncio.wait_for(accepted[-1].wait_closed(), 5)
            listener.close()
            # Reuse the files as written by the first app. Never reseed on restart.
            bad_handshake = True
            report("restarting test app")
            with loop.isolated_child(command, folder) as app:
                await confirmed(app, 4, stamp)
                if bad_handshake or len(requests) != 8 or proxy_probes < 10:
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
    check_live_json()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--identifier", required=True)
    parser.add_argument("--relative-key", action="store_true",
                        help="Keep spaces out of the private key path, so that only known_hosts has them")
    parser.add_argument("--plain-path", action="store_true",
                        help="Use a profile path without spaces, for builds that cannot handle them")
    args = parser.parse_args()
    exe = args.exe.resolve(strict=True)
    # Windows account names can contain spaces. Pass such a profile path to the real ssh.exe,
    # for both the private key and known_hosts.
    with tempfile.TemporaryDirectory(prefix="sshnet_app_" if args.plain_path else "sshnet app ") as temp:
        directory = fresh_config(exe, args.identifier, Path(temp))
        key = "client" if args.relative_key else str(Path(temp) / "client")
        asyncio.run(exercise([str(exe), "--sshnet-startup"], Path(temp), directory, key))
