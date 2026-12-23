"""Does Windows ssh.exe exit (and close its pipes) when the remote command ends
while our end keeps stdin open?  Loopback only, temporary keys.

  --mode asyncssh : the project's AsyncSSH loopback fixture answers the exec request
  --mode sshd     : a throw-away, unprivileged OpenSSH sshd inside WSL (own config,
                    own host key, own authorized_keys, 127.0.0.1, random high port).
                    The system sshd, its config and the WSL account's own keys are untouched.
"""

import argparse
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "tests"))
import ssh_loopback as loop  # noqa: E402

SSH = Path(os.environ["SystemRoot"]) / "System32" / "OpenSSH" / "ssh.exe"
CASES = [
    ("exit137", "sh -c 'exit 137'", b"", 137),
    ("killed137", "sh -c 'echo Killed >&2; exit 137'", b"Killed\n", 137),
    ("exit0", "true", b"", 0),
    ("exit3", "sh -c 'echo some other failure >&2; exit 3'", b"some other failure\n", 3),
    ("late1", "sh -c 'sleep 1.5; exit 1'", b"", 1),
]


def args_for(port, user, command):
    return [str(SSH), "-F", "NUL", "-T", "-S", "none", "-o", "ControlMaster=no",
            "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
            "-o", "EscapeChar=none", "-o", "StdinNull=no", "-o", "BatchMode=yes",
            "-o", "IdentityAgent=none", "-o", "IdentitiesOnly=yes", "-o", "GlobalKnownHostsFile=none",
            "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=known_hosts",
            "-o", "HostKeyAlias=sshnet-default", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
            "-o", "ConnectTimeout=5", "-i", "client", "-p", str(port), "-l", user, loop.HOST, command]


async def sample(folder, port, user, command, hold):
    begin = monotonic()
    proc = await asyncio.create_subprocess_exec(
        *args_for(port, user, command), cwd=folder, env=loop.isolated_env(folder),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW)
    seen = dict(first_err=None, err_eof=None, out_eof=None)
    text = bytearray()
    output = bytearray()

    async def watch_err():
        while data := await proc.stderr.read(4096):
            seen["first_err"] = seen["first_err"] or monotonic() - begin
            text.extend(data)
        seen["err_eof"] = monotonic() - begin

    async def watch_out():
        while data := await proc.stdout.read(4096):
            output.extend(data)
        seen["out_eof"] = monotonic() - begin

    tasks = [asyncio.create_task(watch_err()), asyncio.create_task(watch_out())]
    woke = None
    try:
        try:
            await asyncio.wait_for(proc.wait(), hold)
        except (TimeoutError, asyncio.TimeoutError):
            # Still running with stdin open. Does a write wake it, as a client frame would?
            woke = "write"
            try:
                proc.stdin.write(b"A" + bytes(8))
                await proc.stdin.drain()
                await asyncio.wait_for(proc.wait(), 4)
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError):
                woke = "close"
                proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except (TimeoutError, asyncio.TimeoutError):
                    woke = "kill"
        took = monotonic() - begin
        if proc.returncode is None:
            proc.kill()                      # our own ssh.exe, by handle
            await proc.wait()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
        return dict(stdout=bytes(output), code=proc.returncode, took=round(took, 2), woke=woke, stderr=bytes(text).replace(b"\r\n", b"\n"),
                    **{k: v if v is None else round(v, 2) for k, v in seen.items()})
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        with_stdin = proc.stdin
        if with_stdin and not with_stdin.is_closing():
            with_stdin.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def report(label, rows, expect_text, expect_code):
    hung = [r for r in rows if r["woke"]]
    wrong = [r for r in rows if r["code"] != expect_code or r["woke"] == "kill"
             or r["stderr"] != expect_text or r["stdout"] or None in (r["err_eof"], r["out_eof"])]
    quick = sorted(r["took"] for r in rows if not r["woke"])
    line = (f"{label:10s} n={len(rows)} stuck-with-stdin-open={len(hung)} "
            f"prompt exits: {len(quick)} (max {quick[-1] if quick else None}s)")
    if hung:
        line += (f"; stuck samples: woke by {[r['woke'] for r in hung]}, exit codes {[r['code'] for r in hung]}, "
                 f"stderr text arrived at {[r['first_err'] for r in hung]}s, stdout EOF at {[r['out_eof'] for r in hung]}s, "
                 f"stderr EOF at {[r['err_eof'] for r in hung]}s")
    if wrong:
        line += f"; UNEXPECTED exit codes {[r['code'] for r in wrong]} stderr {[r['stderr'][:60] for r in wrong[:2]]}"
    print(line, flush=True)
    if wrong or not rows:
        raise RuntimeError(f"{label}: missing sample, wrong result or forced termination")
    return len(hung)


async def with_asyncssh(args):
    with tempfile.TemporaryDirectory(prefix="sshnet_exitprobe_") as temp:
        folder = Path(temp)
        key, public = loop.prepare_keys(folder)
        table = {command: (text, code, name) for name, command, text, code in CASES}

        async def dispatch(session):
            text, code, name = table.get(session.command, (b"", 1, "?"))
            if name == "late1":
                await asyncio.sleep(1.5)
            if text:
                session.stderr.write(text)
            session.exit(code)

        total = 0
        async with await loop.ssh_service(key, public, lambda *a: False, process_factory=dispatch) as server:
            results = {name: [] for name, *_ in CASES}
            for _ in range(args.repeat):
                for name, command, text, code in CASES:
                    results[name].append(await sample(folder, server.get_port(), loop.USER, command, args.hold))
                    await asyncio.sleep(.25)
            for name, command, text, code in CASES:
                total += report(name, results[name], text, code)
        print(f"SUMMARY asyncssh fixture: {total} of {args.repeat * len(CASES)} samples left ssh.exe running with stdin open", flush=True)


async def with_sshd(args):
    from _sandbox import Sandbox

    with tempfile.TemporaryDirectory(prefix="sshnet_exitprobe_") as temp:
        folder = Path(temp)
        _, public = loop.prepare_keys(folder)
        async with Sandbox(public.export_public_key().decode().strip(), test="exit") as sandbox:
            (folder / "known_hosts").write_text("sshnet-default " + sandbox.host_public + "\n", encoding="ascii")
            port = sandbox.ports["normal"]
            first = await sample(folder, port, "probe", "sh -c 'echo ready >&2; exit 7'", args.hold)
            report("login", [first], b"ready\n", 7)
            total = 0
            for name, command, text, code in CASES:
                rows = []
                for _ in range(args.repeat):
                    rows.append(await sample(folder, port, "probe", command, args.hold))
                    await asyncio.sleep(.25)
                total += report(name, rows, text, code)
            print(f"PASS private sshd: {total}/{args.repeat * len(CASES)} needed stdin activity")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("asyncssh", "sshd"), required=True)
    parser.add_argument("--repeat", type=int, default=20)
    parser.add_argument("--hold", type=float, default=10)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 20 or not 2 <= args.hold <= 30:
        parser.error("Expected 1..20 repetitions and 2..30 seconds of hold time")
    asyncio.run(with_asyncssh(args) if args.mode == "asyncssh" else with_sshd(args))
