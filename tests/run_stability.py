"""Run the Windows loopback regression plan serially in a private Windows job."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

if sys.platform != "win32":
    sys.exit("This review runner requires Windows.")

import msvcrt
import psutil
import win32api
import win32con
import win32job

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "src-tauri" / "target"
PLAN = ROOT / "tests" / "regression" / "windows.txt"


def baseline():
    """Keep endpoint addresses out of logs and identify processes by PID and start time."""
    apps = [p for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "sshnet-share.exe"]
    children = [c for p in apps for c in p.children() if c.name().lower() == "ssh.exe"]
    return {p.pid: p.create_time() for p in apps + children}, {c.pid for c in children}


class Monitor:
    def __init__(self):
        self.identity, self.ssh = baseline()
        self.transport = None
        self.sample()
        print(f"Protecting {len(self.identity)} existing processes and {len(self.transport)} SSH connections", flush=True)

    def sample(self):
        for pid, start in self.identity.items():
            if psutil.Process(pid).create_time() != start:
                raise RuntimeError("Protected process changed")
        rows = psutil.net_connections("tcp")
        current = {(c.pid, c.laddr, c.raddr) for c in rows
                   if c.pid in self.ssh and c.status == psutil.CONN_ESTABLISHED}
        if self.transport is None:
            self.transport = current
        if not self.transport.issubset(current):
            raise RuntimeError("An existing SSH connection changed. Stopping this review.")
        high = len({c.laddr.port for c in rows if c.laddr.port >= 49152})
        tw = sum(c.status == psutil.CONN_TIME_WAIT for c in rows)
        free = psutil.virtual_memory().available / 2**20
        if high >= 2950 or tw >= 4500 or free < 650:
            raise RuntimeError("Host under resource pressure. Stopping this review.")
        return high, tw, int(free)


@contextmanager
def isolated(args, env, log):
    # Assign while suspended, before cargo, Node or Python can spawn a child.
    job = win32job.CreateJobObject(None, "sshnet-review-" + uuid.uuid4().hex)
    proc = None
    try:
        kind = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, kind)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, kind, limits)
        proc = subprocess.Popen(args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=win32con.CREATE_SUSPENDED |
                                subprocess.CREATE_NO_WINDOW)
        handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, proc.pid)
        try:
            win32job.AssignProcessToJobObject(job, handle)
        finally:
            handle.Close()
        psutil.Process(proc.pid).resume()
        yield proc
    finally:
        job.Close()
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint():
    """Hash material inputs independently from the documentation and build tree."""
    fixed = ["package.json", "package-lock.json", "vite.config.ts", "playwright.config.ts",
             "tsconfig.json", "tsconfig.node.json", "index.html", "src-tauri/Cargo.toml",
             "src-tauri/Cargo.lock", "src-tauri/tauri.conf.json", "src-tauri/build.rs"]
    names = set(fixed)
    for folder in ["src", "public", "src-tauri/src", "src-tauri/icons", "src-tauri/capabilities", "tests"]:
        for path in (ROOT / folder).rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".md":
                continue
            names.add(path.relative_to(ROOT).as_posix())
    rows = {name: sha((ROOT / name).read_bytes()) for name in sorted(names)}
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    return sha(payload), rows


def fixture_args(folder, source_hash):
    data = json.loads((folder / "fixture.json").read_bytes())
    identifier = data["identifier"]
    exe = Path(data["exe"]).resolve(strict=True)
    if not re.fullmatch(r"com\.sshnet\.loopback\.[a-f0-9]{32}", identifier):
        raise ValueError("Invalid test ID")
    if exe != folder / "review" / identifier / "sshnet-loopback-smoke.exe":
        raise ValueError("Unexpected executable path")
    image = exe.read_bytes()
    if data.get("source_sha256") != source_hash or data.get("exe_sha256") != sha(image):
        raise ValueError("Source, test or executable changed. Rerun the smoke case.")
    for marker in (identifier.encode(), b"-F NUL -o IdentityAgent=none", (ROOT / "src-tauri/src/lease_helper.py").read_bytes()):
        if marker not in image:
            raise ValueError("Stale or unisolated test app. Run the smoke build again.")
    return ["--exe", str(exe), "--identifier", identifier]


def command(parts, folder, source_hash):
    args = parts[:]
    if "@fixture" in args:
        pos = args.index("@fixture")
        args[pos:pos + 1] = fixture_args(folder, source_hash)
    if args[0] == "python":
        args[0] = sys.executable
    elif args[0] == "npm":
        cli = Path(shutil.which("npm.cmd")).parent / "node_modules/npm/bin/npm-cli.js"
        args[:1] = [shutil.which("node"), str(cli)]
    elif args[0] != "cargo":
        raise ValueError("Unexpected program in test plan")
    return args


def run(name, timeout, parts, folder, monitor):
    while True:
        high, tw, free = monitor.sample()
        if high < 1450 and free > 1350:
            break
        time.sleep(3)
    # Respect a lower local limit when sharing a computer with live tunnels.
    jobs = min(4, max(1, int(os.environ.get("CARGO_BUILD_JOBS", "4"))))
    env = dict(os.environ, CARGO_TARGET_DIR=str(folder), CARGO_BUILD_JOBS=str(jobs),
               PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    before, manifest = fingerprint()
    (folder / ("inputs-" + before + ".json")).write_text(json.dumps(manifest, indent=2), encoding="utf8")
    started = datetime.now(timezone.utc).isoformat()
    start = time.monotonic()
    path = folder / (name + ".log")
    print(f"{datetime.now():%H:%M:%S}  {name}", flush=True)
    count = 0
    peaks = [high, tw, free]
    argv = command(parts, folder, before)
    exe_hash = sha(Path(argv[argv.index("--exe") + 1]).read_bytes()) if "@fixture" in parts else None
    with path.open("wb") as log, isolated(argv, env, log) as proc:
        while True:
            high, tw, free = monitor.sample()
            count += 1
            peaks = [max(high, peaks[0]), max(tw, peaks[1]), min(free, peaks[2])]
            if time.monotonic() - start > timeout:
                raise TimeoutError(f"Exceeded {timeout}s in {name}")
            try:
                code = proc.wait(timeout=.8)
                break
            except subprocess.TimeoutExpired:
                pass
    monitor.sample()
    duration = round(time.monotonic() - start, 1)
    if fingerprint()[0] != before:
        raise RuntimeError("Source or test inputs changed during the run. Repeat this case.")
    if "@fixture" in parts:
        fixture_args(folder, before)
    if name == "smoke":
        if code:
            raise RuntimeError("Smoke build failed. See smoke.log")
        output = path.read_text(encoding="utf8", errors="replace").splitlines()[-1]
        fixture = json.loads(output)
        binary = Path(fixture["exe"]).resolve(strict=True)
        if not binary.is_relative_to(folder / "review"):
            raise ValueError("Unexpected smoke binary")
        exe_hash = sha(binary.read_bytes())
        fixture.update(source_sha256=before, exe_sha256=exe_hash)
        (folder / "fixture.json").write_text(json.dumps(fixture), encoding="utf8")
        fixture_args(folder, before)
    record = dict(case=name, command=parts, started_utc=started, finished_utc=datetime.now(timezone.utc).isoformat(),
                  inputs_sha256=before, smoke_sha256=exe_hash, log_sha256=sha(path.read_bytes()),
                  elapsed=duration, code=code, ports=peaks[0], tw=peaks[1],
                  min_available_mib=peaks[2], samples=count)
    with (folder / "runs.jsonl").open("a", encoding="utf8") as out:
        print(json.dumps(record), file=out)
    print(f"  {name} exit={code} in {duration}s, peak ports={peaks[0]} TIME_WAIT={peaks[1]}", flush=True)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="Dedicated subdirectory name within src-tauri/target")
    parser.add_argument("--only", nargs="+", help="Select named cases in plan order")
    parser.add_argument("--from-case", help="Resume at this case with the same isolated build")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    plan = {}
    for line in PLAN.read_text(encoding="utf8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, seconds, *parts = line.split()
            if not re.fullmatch(r"[a-zA-Z0-9-]+", name) or name in plan:
                parser.error(f"Invalid test name {name}")
            plan[name] = int(seconds), parts
    if args.list:
        print(" ".join(plan))
        return
    tag = args.target or "review-" + uuid.uuid4().hex
    if not re.fullmatch(r"(review|stability)-[a-zA-Z0-9_.-]+", tag):
        parser.error("Use a dedicated review-* or stability-* directory")
    folder = (TARGET / tag).resolve()
    if folder.parent != TARGET.resolve() or folder.name != tag:
        parser.error("Unsafe build path")
    if args.from_case and args.from_case not in plan or set(args.only or []) - set(plan):
        parser.error("Unknown test name")
    folder.mkdir(parents=True, exist_ok=True)
    print("Output", folder, flush=True)
    failed = []
    with (TARGET / "sshnet-review.lock").open("a+b") as lock:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        monitor = Monitor()
        skipping = bool(args.from_case)
        for name, (seconds, parts) in plan.items():
            if name == args.from_case:
                skipping = False
            if skipping or args.only and name not in args.only:
                continue
            if run(name, seconds, parts, folder, monitor):
                failed.append(name)
    if failed:
        sys.exit(f"Failed cases: {failed}")
    print("All selected cases passed")


if __name__ == "__main__":
    main()
