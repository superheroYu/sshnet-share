"""End-to-end check against a real OpenSSH server.

  isolated smoke build -> Windows ssh.exe -> TCP test relay (127.0.0.1) -> sandboxed, unprivileged
  OpenSSH sshd inside WSL -> the product's own helper -> 127.0.0.1:<remote port>

Everything is disposable: unique app identifier, private profile directory, temporary keys,
loopback only, random high ports. Faults are injected only in the relay and private namespace.
"""

import argparse
import asyncio
import json
from pathlib import Path
import random
import sys
import tempfile
from time import monotonic

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tests" / "regression"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(HERE))
from _sandbox import Sandbox     # noqa: E402
import verify_app as va          # noqa: E402
import ssh_loopback as loop      # noqa: E402

HOST = loop.HOST
log = va.log
FAILS = []


def verdict(ok, text):
    if not ok:
        FAILS.append(text)
    log(("PASS " if ok else "FAIL ") + text)


class Relay:
    """Forwards the test client's SSH TCP connection; can stall it or cut it."""

    def __init__(self):
        self.target = None
        self.gate = asyncio.Event()
        self.gate.set()
        self.pairs = set()
        self.times = []

    async def start(self):
        self.server = await asyncio.start_server(self.handle, HOST, 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def handle(self, reader, writer):
        self.times.append(monotonic())
        try:
            up_reader, up_writer = await asyncio.open_connection(HOST, self.target)
        except OSError:
            writer.close()
            return
        pair = (writer, up_writer)
        self.pairs.add(pair)

        async def pump(source, sink):
            try:
                while data := await source.read(65536):
                    await self.gate.wait()          # outage: keep both sockets open, move nothing
                    sink.write(data)
                    await sink.drain()
            except (ConnectionError, OSError):
                pass

        tasks = [asyncio.create_task(pump(reader, up_writer)), asyncio.create_task(pump(up_reader, writer))]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            task.cancel()
        for item in pair:
            item.close()
        self.pairs.discard(pair)

    def cut(self):
        for pair in list(self.pairs):
            for item in pair:
                item.transport.abort()


class AppLog:
    def __init__(self, config):
        self.path = config / "logs" / "current.jsonl"
        self.seen = 0

    def fresh(self):
        if not self.path.is_file():
            return []
        lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        new, self.seen = lines[self.seen:], len(lines)
        out = []
        for line in new:
            try:
                entry = json.loads(line)
                out.append((entry.get("level"), str(entry.get("message"))))
            except ValueError:
                out.append(("?", line[:200]))
        return out


async def main(args):
    exe = args.exe.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="sshnet_r3real_") as temp:
        folder = Path(temp)
        _, public = loop.prepare_keys(folder)
        key = public.export_public_key().decode().strip()
        config = va.fresh_config(exe, args.identifier, folder)
        applog = AppLog(config)
        state = dict(accepted=0, probes=0, blasted=0, bulk={}, go=asyncio.Event())
        proxy = await asyncio.start_server(va.local_proxy("http", state), HOST, 0)
        proxy_port = proxy.sockets[0].getsockname()[1]
        relay = Relay()
        await relay.start()
        sandbox = Sandbox(key)
        child = None
        started = False
        try:
            await sandbox.__aenter__()
            started = True
            remote_port = sandbox.ports["data"]
            log(f"three private OpenSSH endpoints; relay 127.0.0.1:{relay.port}; data port {remote_port}")
            relay.target = sandbox.ports["normal"]
            profile = dict(id="real", name="real", authMethod="key", tunnelMode="autoRelease",
                           sshHost=HOST, sshPort=relay.port, sshUser="probe", privateKeyPath="client",
                           localProxyHost=HOST, localProxyPort=proxy_port, localProxyProtocol="http",
                           remoteBindHost=HOST, remoteProxyPort=remote_port, connectTimeoutSeconds=5,
                           reconnectEnabled=True, reconnectIntervalSeconds=3)
            (config / "profiles.json").write_text(json.dumps([profile]), encoding="utf-8")
            (config / "resume.json").write_text(json.dumps(["real"]), encoding="utf-8")
            (config / "known_hosts").write_text(f"sshnet-real {sandbox.host_public}\n", encoding="ascii")

            def stamp():
                try:
                    return loop.read_live_json(config / "profiles.json")[0].get("lastConnectedAt") or 0
                except (ValueError, OSError, IndexError):
                    return 0

            def resume():
                try:
                    ids = loop.read_live_json(config / "resume.json")
                    targets = json.loads((config / "resume-targets.json").read_bytes())
                    if sorted(ids) != sorted(targets) or not all(targets.values()):
                        return None
                    return ids
                except (ValueError, OSError):
                    return None

            async def ready(previous, timeout):
                deadline = monotonic() + timeout
                while monotonic() < deadline:
                    if app.poll() is not None:
                        raise RuntimeError("The test app exited")
                    if stamp() > previous:
                        return stamp()
                    await asyncio.sleep(.1)
                raise TimeoutError("tunnel did not come up")

            def show(limit=12):
                for level, message in applog.fresh()[-limit:]:
                    print(f"      APPLOG {level} {message[:200]}", flush=True)

            child = loop.isolated_child([str(exe), "--sshnet-startup"], folder)
            app = child.__enter__()
            state["app"] = app
            launched = monotonic()

            # 1. start-up, integrity, lease renewal across a real sshd
            first = await ready(0, 40)
            verdict(state["probes"] > 0, "positive HTTP CONNECT verification before sharing")
            verdict(resume() == ["real"], "legacy ID migrated to the companion target record")
            verdict(await sandbox.control("listening"), f"private OpenSSH listener ready after {monotonic() - launched:.2f}s")
            stats = dict(rounds=0, bytes=0)
            await va.echo_round("http", remote_port, 1 << 20, stats)
            await va.gen_round("http", remote_port, 4 << 20, stats)
            begin = monotonic()

            async def worker(index):
                # Bound short transfers to two starts per second per worker.
                while monotonic() - begin < 20:
                    if index % 3 == 2:
                        await va.gen_round("http", remote_port, random.randint(1, 4 << 20), stats)
                    else:
                        await va.echo_round("http", remote_port, random.randint(1, 2 << 20), stats)
                    await asyncio.sleep(.5)

            await asyncio.gather(*(worker(i) for i in range(6)))
            took = monotonic() - begin
            log(f"soak through real sshd: {stats['rounds']} verified transfers, {stats['bytes'] / 2**20:.0f} MiB in {took:.1f}s "
                f"({stats['bytes'] / 2**20 / took:.1f} MiB/s), SHA-256 match on every stream")
            while monotonic() - launched < 80:
                await va.echo_round("http", remote_port, 65536, stats)
                await asyncio.sleep(5)
            verdict(stamp() == first and len(relay.times) == 1 and app.poll() is None,
                    f"one SSH connection for {monotonic() - launched:.0f}s (longer than the 60s lease): heartbeats renew across real sshd")
            show(6)

            # 2. reconnects meet a server where python3 is missing, then not executable, then healthy again
            applog.fresh()
            fault = monotonic()
            relay.target = sandbox.ports["notfound"]
            marks = len(relay.times)
            relay.cut()
            log("FAULT: SSH connection cut; the server now has no python3 on PATH")
            seen = []
            phase = "notfound"
            while monotonic() - fault < 150:
                for level, message in applog.fresh():
                    if level == "ERROR":
                        seen.append((round(monotonic() - fault, 1), phase, message[:90]))
                missing = sum(1 for _, p, m in seen if p == "notfound" and "Python 3.8" in m)
                denied = sum(1 for _, p, m in seen if p == "denied" and ("Python 3.8" in m or "启动失败" in m))
                if phase == "notfound" and missing >= 3:
                    phase = "denied"
                    relay.target = sandbox.ports["denied"]
                    log(f"  +{monotonic() - fault:.1f}s three failed starts seen; the server's python3 is now present but not executable")
                elif phase == "denied" and denied >= 2:
                    phase = "healthy"
                    relay.target = sandbox.ports["normal"]
                    log(f"  +{monotonic() - fault:.1f}s two more failed starts seen; the server is healthy again")
                    break
                if app.poll() is not None:
                    raise RuntimeError("The test app exited")
                await asyncio.sleep(.2)
            for item in seen:
                print(f"      +{item[0]:5.1f}s [{item[1]}] {item[2]}", flush=True)
            second = await ready(first, 120)
            back = monotonic() - fault
            await va.echo_round("http", remote_port, 1 << 18, stats)
            attempts = [round(t - fault, 1) for t in relay.times[marks:]]
            verdict(phase == "healthy" and len(attempts) >= 6 and second > first and resume() == ["real"],
                    f"after {len(attempts) - 1} failed helper starts on real sshd the tunnel came back on port {remote_port} "
                    f"at +{back:.1f}s with resume kept; SSH connections at {attempts}")
            gaps = [round(b - a, 1) for a, b in zip(attempts, attempts[1:])]
            verdict(bool(gaps) and max(gaps) < 60, f"no long stall between attempts (gaps {gaps})")

            # 3. the network stalls in both directions without any TCP reset
            await asyncio.sleep(12)
            applog.fresh()
            marks = len(relay.times)
            fault = monotonic()
            relay.gate.clear()
            log("FAULT: relay stops moving bytes in both directions (sockets stay open on both sides)")
            released = None
            while monotonic() - fault < 100:
                if released is None and not await sandbox.control("listening"):
                    released = monotonic() - fault
                    log(f"  +{released:.1f}s the remote helper released port {remote_port} by itself (sshd still holds the dead connection)")
                await asyncio.sleep(1)
            sessions = await sandbox.control("sessions")
            verdict(sessions > 0, "real SSH transport still present during the outage")
            log(f"  +{monotonic() - fault:.1f}s established connections on the sshd port during the outage: {sessions}; client attempts at "
                f"{[round(t - fault, 1) for t in relay.times[marks:]]}")
            relay.cut()
            relay.gate.set()
            restored = monotonic()
            log(f"  +{restored - fault:.1f}s network restored")
            third = await ready(second, 120)
            await va.echo_round("http", remote_port, 1 << 18, stats)
            log(f"RESULT outage on real sshd: port released at +{released and round(released, 1)}s, tunnel usable again "
                f"{monotonic() - restored:.1f}s after the network came back; resume {resume()}")
            show(8)
            verdict(released is not None and released <= 62 and third > second and resume() == ["real"],
                    "helper released the port within one lease during a silent outage and the same port was re-established afterwards")

            # 4. the helper process is frozen (cannot answer, cannot exit) with real sshd in between
            await asyncio.sleep(12)
            marks = len(relay.times)
            fault = monotonic()
            await sandbox.control("freeze")
            log("FAULT: suspended the verified helper through its sandbox-local pidfd")
            gone = None
            try:
                while monotonic() - fault < 100:
                    if gone is None and len(relay.pairs) == 0:
                        gone = monotonic() - fault
                        log(f"  +{gone:.1f}s client dropped the frozen helper's SSH connection")
                    await asyncio.sleep(.5)
            finally:
                await sandbox.control("resume")
            busy_attempts = [round(t - fault, 1) for t in relay.times[marks:]]
            resumed = monotonic()
            fourth = await ready(third, 120)
            await va.echo_round("http", remote_port, 1 << 18, stats)
            log(f"RESULT freeze: client gave up at +{gone}s, attempts while occupied {busy_attempts}, "
                f"usable {monotonic() - resumed:.1f}s after resume")
            show(8)
            verdict(gone is not None and gone <= 70 and fourth > third and bool(busy_attempts)
                    and resume() == ["real"], "frozen helper timed out and the same listener recovered")

            # 5. closing the app releases the remote port at once
            before = await sandbox.control("listening")
            begin = monotonic()
            child.__exit__(None, None, None)
            child = None
            gone = None
            while monotonic() - begin < 15:
                if not await sandbox.control("listening"):
                    gone = monotonic() - begin
                    break
                await asyncio.sleep(.3)
            verdict(before and gone is not None, f"app terminated: remote listener gone after {gone and round(gone, 1)}s (stdin EOF through real sshd)")
        except Exception as error:      # noqa: BLE001
            FAILS.append(f"{type(error).__name__}: {error}")
            log(f"ERROR {type(error).__name__}: {error}")
            for level, message in applog.fresh()[-15:]:
                print(f"      APPLOG {level} {message[:200]}", flush=True)
        finally:
            if child is not None:
                child.__exit__(None, None, None)     # terminates only this test's own job object
            relay.cut()
            relay.server.close()
            proxy.close()
            if started:
                await sandbox.__aexit__(None, None, None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--identifier", required=True)
    arguments = parser.parse_args()
    asyncio.run(asyncio.wait_for(main(arguments), 900))
    log("SUMMARY real_e2e: " + ("ALL CHECKS PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}"))
    sys.exit(1 if FAILS else 0)
