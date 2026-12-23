"""Independent configured-proxy checks for a disposable release candidate smoke build.

'start' classifies HTTP and SOCKS responses, tests transient failures, then
transfers ownership of five test ports to new HTTP listeners. 'edit' checks
the restore policy for hand-edited proxy endpoints and legacy permissions.
'drop' ends the SSH session while the app is still checking a genuine proxy
that took over an approved port. 'revoke' rejects a replacement while another
program holds resume.json, then releases the file and restarts the app.
All sockets use IPv4 loopback. Only the smoke app owns challenge targets.
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from contextlib import ExitStack, suppress
from pathlib import Path
from time import monotonic

import psutil
import win32file

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "regression"))
sys.path.insert(0, str(ROOT / "tests"))
import verify_app as va  # noqa: E402
from ssh_app_smoke import lock_exclusively  # noqa: E402

HOST, loop = va.HOST, va.loop
FAILS = []
WEB = {"web200": b"200 OK", "web301": b"301 Moved Permanently", "web400": b"400 Bad Request", "web403": b"403 Forbidden",
       "web404": b"404 Not Found", "web405": b"405 Method Not Allowed", "web407": b"407 Proxy Authentication Required",
       "web502": b"502 Bad Gateway", "web503": b"503 Service Unavailable"}
BODY = b"<h1>private local web service</h1>"
# Lines of the app log, the same in 0.1.5-rc.2 and 0.1.5-rc.3
STARTED = "SSH 反向隧道已启动，pid="
SSH_ENDED = ("ssh.exe 已退出", "自动释放模式未收到有效的心跳")
REJECTED = "本地代理已更换，已暂停自动恢复"
RECORD_LOCKED = "读取隧道恢复记录失败"


def log(text):
    print(text, flush=True)


def verdict(ok, text):
    log(("PASS " if ok else "FAIL ") + text)
    if not ok:
        FAILS.append(text)


def owns(pid, port):
    proc = psutil.Process(pid)
    sockets = proc.net_connections if hasattr(proc, "net_connections") else proc.connections
    return any(c.status == psutil.CONN_LISTEN and (c.laddr.ip, c.laddr.port) == (HOST, port) for c in sockets(kind="tcp4"))


class Remote(va.Remote):
    """Helper commands for every port (auto) and native reverse forwards (standard); both are recorded."""

    def __init__(self, folder, ports, mode):
        super().__init__(folder, ports)
        self.mode = mode
        self.allowed = set(ports)
        self.forwards = {}
        self.sessions = defaultdict(int)

    def forward(self, conn, host, port):
        if self.mode != "standard" or host != HOST or port not in self.allowed:
            return super().forward(conn, host, port)
        self.sessions[port] += 1
        self.forwards[port] = conn
        return True

    async def dispatch(self, session):
        if self.mode != "autoRelease":
            self.unexpected.append(("command in standard mode", str(session.command)[:50]))
            session.exit(1)
            return
        if session.command in self.commands:
            self.sessions[self.commands[session.command]] += 1
        await super().dispatch(session)


class Lab:
    def __init__(self, exe, identifier, folder, mode):
        self.exe, self.identifier, self.folder, self.mode = exe, identifier, folder, mode
        self.cases = {}          # name -> dict(protocol, flavour, allow)
        self.local, self.ports, self.servers = {}, {}, {}
        self.accepts = defaultdict(int)
        self.hits = defaultdict(list)       # name -> [(seconds since app start, first bytes)]
        self.traffic = defaultdict(int)     # name -> forwarded requests that reached the local service
        self.states = {}
        self.child = self.app = None
        self.t0 = monotonic()
        self.log_seen = 0
        self.errors = []
        self.replacements = []
        self.ssh = None
        # The first check of a 'held' proxy stays open until the scenario releases it.
        self.checking, self.release, self.expired = asyncio.Event(), asyncio.Event(), False

    # ------------------------------------------------------------ local services
    def note(self, name, what):
        self.hits[name].append((round(monotonic() - self.t0, 1), what))

    async def pump(self, reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            with suppress(Exception):
                writer.close()

    async def hold(self, seconds):
        with suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(self.release.wait(), seconds)

    async def http(self, name, flavour, reader, writer):
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        line = head.split(b"\r\n", 1)[0]
        self.note(name, line[:40].decode("latin1"))
        if flavour.startswith("web"):
            if flavour == "web200x":                       # 200 without a body, then a normal 400 for the garbage
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                with suppress(asyncio.TimeoutError, TimeoutError):
                    await asyncio.wait_for(reader.read(64), 5)
                writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            extra = b'Proxy-Authenticate: Basic realm="x"\r\n' if flavour == "web407" else b""
            if not line.startswith(b"CONNECT "):
                self.traffic[name] += 1
            writer.write(b"HTTP/1.1 " + WEB[flavour] + b"\r\nContent-Type: text/html\r\n" + extra
                         + b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(BODY) + BODY)
            await writer.drain()
            return
        if not line.startswith(b"CONNECT "):
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        target = line.split(b" ")[1].decode()
        host = target.rpartition(":")[0]
        if flavour in ("flaky502", "flaky503") and len(self.hits[name]) == 1:
            status = WEB["web" + flavour[-3:]]
            writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        if flavour == "slow25":
            await asyncio.sleep(2.5)
        if flavour == "slow35":
            await asyncio.sleep(3.5)
        if flavour == "held" and host == HOST:
            self.checking.set()
            await self.hold(2.2)                           # the app allows 3 s for this reply
        if host == "echo.test":                            # the data path of a started share; no DNS, no dialling
            self.traffic[name] += 1
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await va.behave("echo.test", reader, writer, self.states[name])
            return
        if flavour in ("ok_close", "ok_hold", "ok_echo"):
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            if flavour == "ok_hold":
                await asyncio.wait_for(reader.read(), 8)
            elif flavour == "ok_echo":
                await self.pump(reader, writer)
            return
        if flavour == "dial_once6" and len(self.hits[name]) == 1:
            # First probe times out. Never connect to a released challenge port.
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await asyncio.sleep(6)
            return
        if flavour not in ("dial_slow4", "fwd_only", "forge", "held"):
            return await loop.verify_http_probe(reader, writer, head, self.app)
        # Delayed or deliberately incomplete forwarding. Check both sockets
        # and limit what crosses them to the two fixed-length challenges.
        match = loop.HTTP_PROBE.fullmatch(head)
        if not match or not 1024 <= int(match[1]) <= 65535:
            self.errors.append((name, "malformed loopback challenge"))
            return
        port = int(match[1])
        client, proxy = writer.get_extra_info("peername"), writer.get_extra_info("sockname")
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        challenge = await asyncio.wait_for(reader.readexactly(16), 5)
        if flavour == "dial_slow4":
            await asyncio.sleep(4)
        if flavour == "held":
            await self.hold(3.8)                           # and another 5 s for the challenge
            self.expired = not self.release.is_set()
        if not await asyncio.to_thread(loop._owns_probe_sockets, self.app, client, proxy, port):
            self.errors.append((name, "challenge target is not the test app"))
            return
        source, sink = await asyncio.open_connection(HOST, port)
        try:
            peer = sink.get_extra_info("sockname")
            if not await asyncio.to_thread(loop._owns_probe_sockets, self.app, client, proxy, port, peer):
                self.errors.append((name, "challenge listener changed"))
                return
            sink.write(challenge)
            await sink.drain()
            reply = await asyncio.wait_for(source.readexactly(16), 5)
            if flavour == "forge":
                writer.write(bytes([reply[0] ^ 1]) + reply[1:])
            elif flavour != "fwd_only":
                writer.write(reply)
            await writer.drain()
        finally:
            sink.close()

    def service(self, name, protocol, flavour):
        inner = None
        if flavour in ("s5_real", "s5_auth"):
            inner = va.local_proxy("socks5", self.states[name], "auth" if flavour == "s5_auth" else "ok")

        async def serve(reader, writer):
            self.accepts[name] += 1
            try:
                if flavour == "rst":
                    self.note(name, "accept+RST")
                    writer.transport.abort()
                    return
                if flavour == "banner":
                    self.note(name, "banner")
                    writer.write(b"SSH-2.0-OpenSSH_for_Windows_9.5\r\n")
                    await writer.drain()
                    await reader.read()
                elif flavour == "mute":
                    self.note(name, "mute")
                    await reader.read()
                elif flavour == "partial":
                    self.note(name, "partial")
                    await reader.readuntil(b"\r\n\r\n")
                    writer.write(b"HTTP/1.1 2")
                    await writer.drain()
                elif flavour == "echo":
                    self.note(name, "echo")
                    await self.pump(reader, writer)
                elif inner is not None:
                    before = self.states[name]["probes"]
                    self.note(name, "socks")
                    await inner(reader, writer)
                    if self.states[name]["probes"] == before:
                        self.traffic[name] += 1
                elif flavour == "s5_wrongver":
                    self.note(name, "socks4 reply")
                    await reader.readexactly(3)
                    writer.write(b"\x04\x5a")
                    await writer.drain()
                elif flavour == "s5_refuse":               # speaks SOCKS5, accepts no offered method
                    self.note(name, "socks 05 ff")
                    await reader.readexactly(3)
                    writer.write(b"\x05\xff")
                    await writer.drain()
                elif flavour == "s5_http":                 # an HTTP server on a SOCKS5 profile
                    self.note(name, "http 400 to socks")
                    await reader.read(3)
                    writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                else:
                    await self.http(name, flavour, reader, writer)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, TimeoutError,
                    ConnectionError, OSError):
                pass
            except Exception as error:      # noqa: BLE001
                self.errors.append((name, repr(error)))
            finally:
                with suppress(Exception):
                    writer.close()
        return serve

    async def listen(self, name, flavour=None, port=0):
        case = self.cases[name]
        server = await asyncio.start_server(self.service(name, case["protocol"], flavour or case["flavour"]), HOST, port)
        self.servers[name] = server
        self.local[name] = server.sockets[0].getsockname()[1]

    async def unlisten(self, name):
        server = self.servers.pop(name)
        server.close()
        await server.wait_closed()

    # ------------------------------------------------------------ fixture
    async def setup(self, cases, resume=True):
        self.cases = cases
        self.host_key, self.public = loop.prepare_keys(self.folder)
        self.config = va.fresh_config(self.exe, self.identifier, self.folder)
        with ExitStack() as reserved:
            for name, case in cases.items():
                self.states[name] = dict(accepted=0, probes=0, bulk={}, go=asyncio.Event(), blasted=0)
                self.ports[name] = reserved.enter_context(loop.listen(0)).getsockname()[1]
                if case["flavour"] in ("closed", "late"):
                    self.local[name] = reserved.enter_context(loop.listen(0)).getsockname()[1]
                else:
                    await self.listen(name)
            self.remote = Remote(self.folder, list(self.ports.values()), self.mode)
            self.ssh = await loop.ssh_service(self.host_key, self.public, self.remote.forward, self.remote.connected,
                                              process_factory=self.remote.dispatch)
        self.ssh_port = self.ssh.get_port()
        self.write_profiles()
        if resume:
            (self.config / "resume.json").write_text(json.dumps(list(cases)), encoding="utf-8")
        (self.config / "known_hosts").write_bytes(b"".join(
            f"sshnet-{name} ".encode() + self.host_key.export_public_key() for name in cases))

    def write_profiles(self, **overrides):
        profiles = []
        path = self.config / "profiles.json"
        stamps = self.stamps() if path.exists() else {}
        for name, case in self.cases.items():
            profile = dict(id=name, name=name, authMethod="key", tunnelMode=self.mode,
                           sshHost=HOST, sshPort=self.ssh_port, sshUser=loop.USER, privateKeyPath="client",
                           localProxyHost=HOST, localProxyPort=self.local[name], localProxyProtocol=case["protocol"],
                           remoteBindHost=HOST, remoteProxyPort=self.ports[name], connectTimeoutSeconds=5,
                           reconnectEnabled=True, reconnectIntervalSeconds=3)
            if case.get("allow"):
                # Bind to the original endpoint before simulating an external edit.
                profile = loop.authorize_http(profile)
            if stamps.get(name):
                profile["lastConnectedAt"] = stamps[name]
            profile.update(overrides.get(name) or {})
            profiles.append(profile)
        path.write_text(json.dumps(profiles), encoding="utf-8")

    def start_app(self):
        self.t0 = monotonic()
        self.child = loop.isolated_child([str(self.exe), "--sshnet-startup"], self.folder)
        self.app = self.child.__enter__()
        for state in self.states.values():
            state["app"] = self.app

    def stop_app(self):
        if self.child is not None:
            child, self.child = self.child, None
            child.__exit__(None, None, None)        # this test's own job object only

    async def teardown(self):
        self.stop_app()
        for child in self.replacements:
            if child.returncode is None:
                child.kill()
            await child.wait()
        if self.ssh is not None:
            self.ssh.close()
        if hasattr(self, "remote"):
            await self.remote.shutdown()
        for server in self.servers.values():
            server.close()

    def stamp(self, name):
        profiles = loop.read_live_json(self.config / "profiles.json")
        return next((p.get("lastConnectedAt") or 0) for p in profiles if p["id"] == name)

    def stamps(self):
        return {p["id"]: p.get("lastConnectedAt") or 0 for p in loop.read_live_json(self.config / "profiles.json")}

    def resume(self):
        return sorted(loop.read_live_json(self.config / "resume.json"))

    def logs(self):
        path = self.config / "logs" / "current.jsonl"
        out = defaultdict(list)
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                with suppress(ValueError):
                    entry = json.loads(line)
                    out[entry.get("profileId") or entry.get("profile_id")].append((entry.get("level"), str(entry.get("message"))))
        return out

    def said(self, name, *texts):
        return sum(any(text in message for text in texts) for _, message in self.logs().get(name, []))

    async def until(self, ready, seconds):
        """Wait for an event in the app or fixture. Returns whether it arrived."""
        end = monotonic() + seconds
        while not ready():
            va.require(self.app.poll() is None, "the test app exited")
            if monotonic() > end:
                return False
            await asyncio.sleep(.1)
        return True

    def listening(self, name):
        port = self.ports[name]
        if self.mode == "standard":
            return owns(os.getpid(), port)
        links = self.remote.links[port]
        return bool(links) and links[-1].proc is not None and links[-1].proc.returncode is None and owns(links[-1].proc.pid, port)

    async def use(self, name, auth=False):
        """A verified 64 KiB echo through the shared remote port."""
        va.require(self.listening(name), f"Expected a listener owned by the test fixture for {name}")
        case = self.cases[name]
        stats = dict(rounds=0, bytes=0)
        try:
            await asyncio.wait_for(va.echo_round(case["protocol"], self.ports[name], 65536, stats, auth=auth), 10)
            return "echo ok"
        except Exception as error:      # noqa: BLE001
            return f"{type(error).__name__}: {error}"[:60]

    async def fetch(self, name):
        """What a server-side user gets with a plain GET through the shared remote port."""
        if not self.listening(name):
            return "no fixture listener"
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(HOST, self.ports[name]), 5)
            try:
                writer.write(b"GET /fixture HTTP/1.1\r\nHost: localhost\r\n\r\n")
                await writer.drain()
                data = await asyncio.wait_for(reader.read(4096), 8)
                return data.split(b"\r\n", 1)[0].decode("latin1") + (" + private body" if BODY in data else "")
            finally:
                writer.close()
        except Exception as error:      # noqa: BLE001
            return f"{type(error).__name__}"

    async def replace(self, name, new_process=False):
        """A web service replaces an approved proxy after the tunnel is live."""
        await self.unlisten(name)
        port = self.local[name]
        if not new_process:
            await self.listen(name, "web200", port)
            return
        # A local fixture child owns the new listener. It accepts test bytes
        # only and never connects anywhere or runs a command from the peer.
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("_replacement.py")),
            str(port), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            env=loop.isolated_env(self.folder), cwd=self.folder, creationflags=subprocess.CREATE_NO_WINDOW)
        self.replacements.append(child)
        line = await asyncio.wait_for(child.stdout.readline(), 10)
        va.require(line.strip() == b"READY" and owns(child.pid, port), "replacement failed to listen")

    def kick(self, name):
        """Drop the SSH transport of one running share from the server side."""
        port = self.ports[name]
        conn = self.remote.forwards.get(port) if self.mode == "standard" else self.remote.links[port][-1].conn
        conn.abort()
        return conn


def case(protocol, flavour, allow=False):
    return dict(protocol=protocol, flavour=flavour, allow=allow)


START = {
    # ---- should start with default settings
    "real": case("http", "real"),
    "real2": case("http", "real"),
    "slow25": case("http", "slow25"),
    "s5_real": case("socks5", "s5_real"),
    "s5_auth": case("socks5", "s5_auth"),
    "s5_refuse": case("socks5", "s5_refuse"),
    "late": case("http", "late"),
    # ---- explicit consent
    "consent403": case("http", "web403", True),
    "consent403_idle": case("http", "web403", True),
    "consent403_gap": case("http", "web403", True),
    "consent_close": case("http", "ok_close", True),
    "consent404": case("http", "web404", True),
    # ---- negative responders and transient failures
    "ok_close": case("http", "ok_close"),
    "ok_hold": case("http", "ok_hold"),
    "ok_echo": case("http", "ok_echo"),
    "fwd_only": case("http", "fwd_only"),
    "forge": case("http", "forge"),
    "dial_slow4": case("http", "dial_slow4"),
    "dial_once6": case("http", "dial_once6"),
    "flaky502": case("http", "flaky502"),
    "flaky503": case("http", "flaky503"),
    "web200": case("http", "web200"),
    "web200x": case("http", "web200x"),
    "web301": case("http", "web301"),
    "web400": case("http", "web400"),
    "web403": case("http", "web403"),
    "web404": case("http", "web404"),
    "web405": case("http", "web405"),
    "web407": case("http", "web407"),
    "web502": case("http", "web502"),
    "web503": case("http", "web503"),
    "banner": case("http", "banner"),
    "echo": case("http", "echo"),
    "mute": case("http", "mute"),
    "rst": case("http", "rst"),
    "partial": case("http", "partial"),
    "slow35": case("http", "slow35"),
    "closed": case("http", "closed"),
    "socks_on_http": case("http", "s5_real"),
    "s5_wrongver": case("socks5", "s5_wrongver"),
    "s5_http": case("socks5", "s5_http"),
    "s5_echo": case("socks5", "echo"),
    "s5_mute": case("socks5", "mute"),
    "s5_closed": case("socks5", "closed"),
}
TRANSIENT = {"flaky502", "flaky503", "dial_once6"}
GENUINE = TRANSIENT | {"real", "real2", "slow25", "s5_real", "s5_auth", "late", "dial_slow4"}
UNOBSERVED = ("consent403_idle", "consent403_gap")
SHOULD_START = GENUINE | {"consent403", "consent_close", *UNOBSERVED}


async def start(lab, args):
    await lab.setup(START)
    lab.start_app()
    late_at = None
    end = monotonic() + args.watch
    while monotonic() < end:
        await asyncio.sleep(.5)
        if lab.app.poll() is not None:
            raise RuntimeError("the test app exited")
        if late_at is None and monotonic() - lab.t0 >= 14:
            await lab.listen("late", "real", lab.local["late"])
            late_at = round(monotonic() - lab.t0, 1)
            log(f"'late' proxy began listening {late_at}s after app start")
    stamps, resume, logs = lab.stamps(), lab.resume(), lab.logs()
    rows = {}
    for name, item in START.items():
        started = bool(stamps.get(name))
        times = [t for t, _ in lab.hits[name]]
        last = [m for level, m in logs.get(name, []) if level in ("WARN", "ERROR")][-1:] or [m for _, m in logs.get(name, [])][-1:]
        row = dict(protocol=item["protocol"], flavour=item["flavour"], allow=item["allow"], started=started,
                   listening=lab.listening(name), resume=name in (resume or []), contacts=len(times),
                   at=times[:3] + (["..."] + times[-1:] if len(times) > 3 else []), last=(last[0][:66] if last else ""))
        if started:
            row["use"] = await lab.use(name, auth=item["flavour"] == "s5_auth")
            if item["flavour"].startswith("web") or item["flavour"] in ("ok_close",):
                row["get"] = await lab.fetch(name)
        rows[name] = row
        log(f"  {name:14s} {json.dumps(row, ensure_ascii=False)}")
    log("RESULT start " + json.dumps(dict(mode=lab.mode, rows=rows, ssh_connections=lab.remote.connections,
                                          unexpected=lab.remote.unexpected, fixture_errors=lab.errors), ensure_ascii=False))
    skipped = [name for name, case in START.items() if case["flavour"] != "closed" and not lab.accepts[name]]
    verdict(not skipped, f"{lab.mode}: every live proxy was contacted, skipped={skipped}")
    started = {n for n, r in rows.items() if r["started"]}
    verdict(SHOULD_START <= started, f"{lab.mode}: usable and consented proxies started ({sorted(SHOULD_START - started)} missing)")
    # SOCKS5 refusal of anonymous authentication is an allowed handshake.
    exposed = started - SHOULD_START - {"s5_refuse"}
    verdict(not exposed, f"{lab.mode}: nothing unverified was shared without consent ({sorted(exposed)} exposed)")
    verdict(all(rows[n].get("use") == "echo ok" for n in GENUINE),
            f"{lab.mode}: verified data through every genuine proxy")
    verdict(all(rows[n]["contacts"] >= 2 and rows[n]["resume"] for n in TRANSIENT),
            f"{lab.mode}: transient failures recovered by re-probing with the record intact")
    verdict(all(rows[n]["contacts"] >= 2 and not rows[n]["started"] for n in ("web502", "web503")),
            f"{lab.mode}: persistent gateway failures never opened a tunnel")
    verdict(lab.remote.connections == len(started), f"{lab.mode}: no SSH session before successful validation")
    verdict(not lab.errors and not lab.remote.unexpected, f"{lab.mode}: fixture saw nothing unexpected {lab.errors[:3]} {lab.remote.unexpected[:3]}")
    retrying = sorted(n for n, r in rows.items() if not r["started"] and r["resume"])
    dropped = sorted(n for n, r in rows.items() if not r["started"] and not r["resume"])
    log(f"NOTE blocked and still retrying (restore record kept): {retrying}")
    log(f"NOTE blocked for good until a manual start (restore record removed): {dropped}")

    # ---------------- a running share whose local port changes hands
    out = {}
    # Test a listener replaced by the same process and by a different PID.
    # The previously authorized exception must not cross a live replacement.
    for name in ("real", "real2", "consent403"):
        va.require(lab.listening(name), f"missing pre-existing tunnel: {name}")
        stamp = lab.stamp(name)
        before = lab.traffic[name]
        await lab.replace(name, new_process=name == "real2")
        received = []
        for _ in range(2):
            received.append(await lab.fetch(name))
        out[name] = dict(received=received, unchanged=lab.stamp(name) == stamp,
                         new_pid=name == "real2", still_listening=lab.listening(name))
        verdict(lab.traffic[name] == before and not (lab.folder / "replacement-get.flag").exists()
                and all("HTTP/" not in response and "private body" not in response for response in received),
                f"{lab.mode} {name}: no HTTP data exposed through the existing tunnel: {received}")
        verdict(out[name]["unchanged"] and out[name]["still_listening"],
                f"{lab.mode} {name}: original SSH session stayed up")
    # A previously approved proxy changed ownership. A loss of SSH must not
    # silently re-enable the exception after strict validation has failed.
    changed = ("real", "consent403", *UNOBSERVED)
    stamps = {n: lab.stamp(n) for n in changed}
    counts = {n: lab.remote.sessions[lab.ports[n]] for n in changed}
    prior_hits = len(lab.hits["consent403"])
    deadline = monotonic() + 3
    while "consent403" in lab.resume() and monotonic() < deadline:
        await asyncio.sleep(.1)
    verdict("consent403" not in lab.resume(), f"{lab.mode}: revoked consent removed from recovery before disconnect")
    for name in ("real", "consent403"):
        lab.kick(name)

    # No forwarded request should tell the running app about either swap.
    # Separate profiles keep the original request-triggered rejection above.
    baseline = {}
    for name in UNOBSERVED:
        va.require(lab.listening(name) and name in lab.resume() and rows[name].get("get", "").startswith("HTTP/1.1 403"),
                   f"{name}: expected an active, recoverable HTTP exception")
        out[name] = {}
        if name == "consent403_gap":
            conn = lab.kick(name)
            await asyncio.wait_for(conn.wait_closed(), 5)
            va.require(lab.remote.sessions[lab.ports[name]] == counts[name], "SSH already reconnected before swap")
        baseline[name] = len(lab.hits[name]), lab.traffic[name]
        await lab.replace(name)
        if name == "consent403_idle":
            lab.kick(name)

    # An SSH loss alone must not discard a valid exception.
    control = "consent_close"
    old_control = lab.remote.sessions[lab.ports[control]]
    lab.kick(control)
    post_abort_hits = {}

    async def check_revoked(phase):
        await asyncio.sleep(12)
        va.require(lab.app.poll() is None, f"test app exited during {phase}")
        targets = loop.read_live_json(lab.config / "resume-targets.json")
        resume = lab.resume()
        for name in changed:
            sessions = lab.remote.sessions[lab.ports[name]]
            exposed = lab.listening(name)
            stamp = lab.stamp(name)
            out[name][phase] = dict(sessions=sessions, listening=exposed, stamp_changed=stamp != stamps[name])
            verdict(sessions == counts[name] and not exposed and stamp == stamps[name],
                    f"{lab.mode} {name}: no SSH reactivation after {phase}")
            if name in UNOBSERVED:
                offset, traffic = baseline[name]
                requests = [line for _, line in lab.hits[name][offset:]]
                out[name][phase].update(requests=requests, resume=name in resume, target=name in targets)
                if phase == "ssh_abort":
                    post_abort_hits[name] = len(requests)
                    verdict(bool(requests) and all(line.startswith("CONNECT 127.0.0.1:") for line in requests),
                            f"{lab.mode} {name}: re-probed the replacement on reconnect: {requests}")
                else:
                    verdict(len(requests) == post_abort_hits[name], f"{lab.mode} {name}: no probe on app restart")
                verdict(name not in resume and name not in targets and lab.traffic[name] == traffic,
                        f"{lab.mode} {name}: no recovery intent or forwarded data after {phase}")
        verdict("consent403" not in lab.resume() and len(lab.hits["consent403"]) == prior_hits,
                f"{lab.mode}: no stale consent probe or recovery record after {phase}")
        verdict(control in resume and control in targets and lab.listening(control)
                and lab.remote.sessions[lab.ports[control]] > old_control
                and await lab.use(control) == "echo ok",
                f"{lab.mode}: unchanged approved proxy still transfers after {phase}")
        verdict(await lab.use("s5_real") == "echo ok", f"{lab.mode}: unaffected profile transfers after {phase}")

    await check_revoked("ssh_abort")
    lab.stop_app()
    await asyncio.sleep(1.5)
    lab.start_app()
    await check_revoked("app_restart")
    verdict(not lab.errors and not lab.remote.unexpected, "no fixture or SSH policy errors on replacement")
    log("RESULT takeover " + json.dumps(dict(mode=lab.mode, rows=out), ensure_ascii=False))


EDIT = {"moved": case("http", "web403", True), "other": case("http", "web200"), "plain": case("http", "real")}


async def edit(lab, args):
    """profiles.json edited by hand while the app is stopped."""
    await lab.setup(EDIT, resume=False)
    (lab.config / "resume.json").write_text(json.dumps(["moved", "plain"]), encoding="utf-8")
    rows = {}

    async def run(label, seconds=14):
        lab.hits.clear()
        lab.start_app()
        await asyncio.sleep(seconds)
        stamps = lab.stamps()
        files = sorted(p.name for p in lab.config.iterdir() if p.is_file())
        rows[label] = dict(moved_started=lab.listening("moved"), plain_started=lab.listening("plain"),
                           probes_moved=len(lab.hits["moved"]), probes_other=len(lab.hits["other"]),
                           resume=lab.resume(), files=files,
                           get_moved=await lab.fetch("moved") if lab.listening("moved") else None,
                           last=([m for level, m in lab.logs().get("moved", [])][-1:] or [""])[0][:70])
        log(f"  {label}: {json.dumps(rows[label], ensure_ascii=False)}")
        lab.stop_app()
        await asyncio.sleep(1.5)
        return stamps

    await run("1 consent given for port A (403 service), restored from a legacy resume.json")
    # the user (or anything else) points the profile at another port; the consent flag stays in the file
    lab.write_profiles(moved=dict(localProxyPort=lab.local["other"]))
    await run("2 port hand-edited to B (plain web 200), consent flag untouched, app restarted")
    targets = lab.config / "resume-targets.json"
    had = targets.is_file()
    (lab.config / "resume.json").write_text(json.dumps(["moved", "plain"]), encoding="utf-8")
    if had:
        targets.unlink()            # this test's own temporary file
    await run("3 same, but only a legacy resume.json exists (upgrade from <= 0.1.4)")
    # A 0.1.5-dev.2 unscoped permission bit with no target digest is insufficient.
    lab.write_profiles(moved=dict(localProxyPort=lab.local["other"], unverifiedProxyScope=None))
    (lab.config / "resume.json").write_text(json.dumps(["moved", "plain"]), encoding="utf-8")
    targets.unlink(missing_ok=True)
    await run("4 edited endpoint with a legacy boolean, no scope and no digest")
    log("RESULT edit " + json.dumps(dict(mode=lab.mode, rows=rows, had_targets_file=had), ensure_ascii=False))
    first, *edited = rows.values()
    verdict(first["moved_started"] and first["plain_started"], f"{lab.mode}: consented and genuine profiles restore")
    verdict(had, "fixture established target-bound recovery before the legacy cases")
    verdict(all(not row["moved_started"] and row["plain_started"] for row in edited),
            f"{lab.mode}: edited or unscoped permissions cannot expose an unrelated endpoint, even with legacy resume")


async def drop(lab, args):
    """SSH ends while the app still checks a genuine proxy that took over an approved port."""
    name = "swapped"
    await lab.setup({name: case("http", "web403", True)})
    lab.start_app()
    va.require(await lab.until(lambda: lab.said(name, STARTED), 30), "the approved share did not start")
    session, stamp = lab.remote.sessions[lab.ports[name]], lab.stamp(name)
    await lab.unlisten(name)
    await lab.listen(name, "held", lab.local[name])
    request = asyncio.create_task(lab.use(name))
    await asyncio.wait_for(lab.checking.wait(), 10)
    va.require(name not in lab.resume(), "the check began without revoking the restart record")
    lab.kick(name)
    dropped = monotonic()
    # The answer is sent only after the monitor has logged the exit. Without
    # that order the scenario proves nothing about either build.
    while not lab.said(name, *SSH_ENDED):
        va.require(not lab.expired, "INCONCLUSIVE: the app did not report the SSH exit while its proxy check was open")
        await asyncio.sleep(.05)
    log(f"  the monitor reported the SSH exit {monotonic() - dropped:.1f}s after the drop, answering the check now")
    lab.release.set()
    log(f"  request that opened the check: {await request}")
    traffic = lab.traffic[name]
    back = await lab.until(lambda: lab.said(name, STARTED) == 2, 25)
    va.require(back or not lab.said(name, REJECTED), "INCONCLUSIVE: the delayed answer missed the time limit of the app")
    verdict(back and lab.remote.sessions[lab.ports[name]] == session + 1 and lab.stamp(name) > stamp,
            f"{lab.mode}: reconnected by itself after the replaced proxy passed the check")
    used = await lab.use(name) if lab.listening(name) else "no fixture listener"
    verdict(used == "echo ok" and lab.traffic[name] == traffic + 1, f"{lab.mode}: verified data through the new proxy: {used}")
    targets = loop.read_live_json(lab.config / "resume-targets.json")
    verdict(lab.resume() == [name] == list(targets), f"{lab.mode}: profile kept for restart: {lab.resume()}")
    verdict(not lab.errors and not lab.remote.unexpected, f"no fixture or SSH policy errors {lab.errors[:3]}")


async def revoke(lab, args):
    """The app rejects a replaced proxy while another program holds resume.json."""
    name, control = "swapped", "steady"
    await lab.setup({name: case("http", "web403", True), control: case("socks5", "s5_real")})
    lab.start_app()
    va.require(await lab.until(lambda: lab.said(name, STARTED) and lab.said(control, STARTED), 30), "the shares did not start")
    port, traffic = lab.ports[name], lab.traffic[name]
    lock = await lock_exclusively(lab.config / "resume.json")
    try:
        # A plain web service. The saved exception alone would accept it again.
        await lab.replace(name)
        received = [await lab.fetch(name) for _ in range(2)]
        verdict(lab.traffic[name] == traffic and not any("HTTP/" in answer for answer in received),
                f"{lab.mode}: sharing blocked at once while resume.json was locked: {received}")
        va.require(await lab.until(lambda: lab.said(name, REJECTED), 10), "the app did not reject the replacement")
        va.require(lab.said(None, RECORD_LOCKED), "the revocation did not meet the locked file")
        await asyncio.sleep(7)                             # outlast two attempts of the 3-second monitor
        va.require(name in json.loads(win32file.ReadFile(lock, 65536)[1]), "resume.json changed while it was locked")
    finally:
        lock.Close()
    # The app writes resume.json first and the targets right after it.
    targets = lambda: sorted(loop.read_live_json(lab.config / "resume-targets.json"))  # noqa: E731
    removed = await lab.until(lambda: name not in lab.resume() and name not in targets(), 12)
    verdict(removed, f"{lab.mode}: revoked profile left both restart records after the lock was released: "
                     f"{lab.resume()} {targets()}")
    verdict(control in lab.resume() and lab.remote.sessions[port] == 1 and lab.listening(name),
            f"{lab.mode}: other restart record and the original SSH session kept")

    lab.stop_app()
    await asyncio.sleep(1.5)
    probes = len(lab.hits[name])
    lab.start_app()
    va.require(await lab.until(lambda: lab.said(control, STARTED) == 2, 30), "the unaffected share did not restore")
    await asyncio.sleep(8)
    after = dict(sessions=lab.remote.sessions[port] - 1, probes=len(lab.hits[name]) - probes, get=await lab.fetch(name))
    verdict(after == dict(sessions=0, probes=0, get="no fixture listener"),
            f"{lab.mode}: nothing shared for the revoked profile after an app restart: {after}")
    verdict(await lab.use(control) == "echo ok", f"{lab.mode}: unaffected profile transfers after the restart")
    verdict(not lab.errors and not lab.remote.unexpected, f"no fixture or SSH policy errors {lab.errors[:3]}")


SCENARIOS = {"start": start, "edit": edit, "drop": drop, "revoke": revoke}


async def main(args):
    image = args.exe.read_bytes()
    va.require(HOST == "127.0.0.1" and b"--weak-network" in image
               and (ROOT / "src-tauri/src/lease_helper.py").read_bytes() in image,
               "Rebuild the isolated release candidate fixture")
    with tempfile.TemporaryDirectory(prefix="sshnet_r5p_") as temp:
        lab = Lab(args.exe.resolve(strict=True), args.identifier, Path(temp), args.mode)
        try:
            async with asyncio.timeout(args.watch + 150):
                await SCENARIOS[args.scenario](lab, args)
        except Exception as error:      # noqa: BLE001
            verdict(False, f"{args.scenario} {args.mode}: {type(error).__name__}: {error}")
            if hasattr(lab, "config"):
                for name, entries in lab.logs().items():
                    for level, message in entries[-3:]:
                        log(f"   APPLOG {level} [{name}] {message[:150]}")
        finally:
            await lab.teardown()
    log(f"SUMMARY {args.scenario} {args.mode}: {'OK' if not FAILS else 'FAILED ' + str(len(FAILS))}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=SCENARIOS)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--identifier", required=True)
    parser.add_argument("--mode", choices=("standard", "autoRelease"), default="autoRelease")
    parser.add_argument("--watch", type=float, default=45)
    args = parser.parse_args()
    if not 25 <= args.watch <= 120:
        parser.error("watch must be between 25 and 120 seconds")
    sys.exit(asyncio.run(main(args)))
