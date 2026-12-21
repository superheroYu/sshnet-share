"""Fable's Windows OpenSSH early-exit checks, with stdin open and no desktop app."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ssh_loopback as loop  # noqa: E402

CASES = [(b"bash: line 1: python3: command not found\n", 127), (b"Killed\n", 137), (b"Killed\n", 1),
         (b"", 137), (b"", 0), (b"some other failure\n", 3)]
COMMAND = "python3 -I -B -c placeholder 12345"  # Recognized and never executed by the test server.


async def check(folder, port, text, status):
    ssh = Path(os.environ["SystemRoot"]) / "System32" / "OpenSSH" / "ssh.exe"
    args = [str(ssh), "-F", "NUL", "-T", "-S", "none", "-o", "ControlMaster=no",
            "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
            "-o", "EscapeChar=none", "-o", "StdinNull=no", "-o", "BatchMode=yes",
            "-o", "IdentityAgent=none", "-o", "IdentitiesOnly=yes", "-o", "GlobalKnownHostsFile=none",
            "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=known_hosts",
            "-o", "HostKeyAlias=sshnet-default", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
            "-i", "client", "-p", str(port), "-l", loop.USER, loop.HOST, COMMAND]
    begin = monotonic()
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=folder, env=loop.isolated_env(folder), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    async def watch(pipe):
        data = await pipe.read()
        return monotonic() - begin, data

    out = asyncio.create_task(watch(proc.stdout))
    err = asyncio.create_task(watch(proc.stderr))
    closed = False
    try:
        # Leave the input pipe open to reproduce the desktop transport.
        try:
            await asyncio.wait_for(proc.wait(), 20)
        except TimeoutError:
            closed = True
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), 5)
        (out_time, stdout), (err_time, stderr) = await asyncio.wait_for(asyncio.gather(out, err), 5)
        if proc.returncode != status or stdout or stderr.replace(b"\r\n", b"\n") != text:
            raise RuntimeError(f"Expected exit {status} with {text!r}, got {proc.returncode} "
                               f"stdout={stdout[:120]!r} stderr={stderr[:160]!r}")
        print(f"PASS remote status={status} stderr={text!r}, ssh.exe exit after {monotonic()-begin:.2f}s, "
              f"stdout EOF {out_time:.2f}s, stderr EOF {err_time:.2f}s, closed stdin first={closed}", flush=True)
    finally:
        if proc.returncode is None:
            proc.kill()
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), 5)
        await asyncio.gather(out, err, return_exceptions=True)


async def main():
    with tempfile.TemporaryDirectory(prefix="sshnet_fable_exit_") as temp:
        folder = Path(temp)
        key, public = loop.prepare_keys(folder)
        requests = []

        async def dispatch(session):
            requests.append(session.command)
            if session.command != COMMAND:
                session.exit(1)
                return
            if text:
                session.stderr.write(text)
            session.exit(status)

        async with await loop.ssh_service(key, public, lambda *a: False, process_factory=dispatch) as server:
            for text, status in CASES:
                await check(folder, server.get_port(), text, status)
        if requests != [COMMAND] * len(CASES):
            raise RuntimeError("Unexpected SSH commands or missing test cases")


if __name__ == "__main__":
    asyncio.run(main())
