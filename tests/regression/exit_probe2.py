"""Which client-side conditions leave Windows ssh.exe running after an immediate remote exit?

Compares the pipe type used by the regression script (asyncio overlapped pipes) with plain
anonymous pipes (what a Rust std::process child gets), and a short command with the product's
real embedded helper command. AsyncSSH loopback fixture, temporary keys, 127.0.0.1 only.
"""

import argparse
import asyncio
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from time import monotonic

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "regression"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ssh_loopback as loop  # noqa: E402
import exit_probe as ep      # noqa: E402

from verify_app import BLOB  # noqa: E402
LONG = f"""python3 -I -B -u -c 'import base64;exec(base64.b64decode("{BLOB}"))' 45678"""
SHORT = "python3 -I -B -c placeholder 12345"
REPLIES = [(b"", 137), (b"Killed\n", 137), (b"", 0), (b"bash: line 1: python3: command not found\n", 127)]


def popen_sample(folder, port, command, hold):
    begin = monotonic()
    proc = subprocess.Popen(ep.args_for(port, loop.USER, command), cwd=folder, env=loop.isolated_env(folder),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    seen = {}

    def drain(name, pipe):
        first = None
        chunks = []
        while data := pipe.read1(4096):
            first = first or monotonic() - begin
            chunks.append(data)
        seen[name] = (first, monotonic() - begin, b"".join(chunks).replace(b"\r\n", b"\n"))

    threads = [threading.Thread(target=drain, args=("out", proc.stdout), daemon=True),
               threading.Thread(target=drain, args=("err", proc.stderr), daemon=True)]
    for thread in threads:
        thread.start()
    woke = None
    try:
        try:
            proc.wait(hold)
        except subprocess.TimeoutExpired:
            woke = "write"
            try:
                proc.stdin.write(b"A" + bytes(8))
                proc.stdin.flush()
                proc.wait(4)
            except (subprocess.TimeoutExpired, OSError):
                woke = "close"
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                proc.wait(5)
        took = monotonic() - begin
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)
        for thread in threads:
            thread.join(5)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass
    return dict(code=proc.returncode, took=round(took, 2), woke=woke,
                stdout=seen["out"][2], stderr=seen["err"][2],
                out_eof=round(seen["out"][1], 2), err_eof=round(seen["err"][1], 2),
                first_err=seen["err"][0])


async def main(args):
    with tempfile.TemporaryDirectory(prefix="sshnet_exitprobe2_") as temp:
        folder = Path(temp)
        key, public = loop.prepare_keys(folder)
        requests = []

        async def dispatch(session):
            requests.append(session.command)
            if session.command != command:
                session.exit(1)
                return
            if text:
                session.stderr.write(text)
            session.exit(code)

        async with await loop.ssh_service(key, public, lambda *a: False, process_factory=dispatch) as server:
            for command in (SHORT, LONG):
                cases = [("anonymous", True), ("overlapped", False)]
                for label, plain in cases:
                    rows = {reply: [] for reply in REPLIES}
                    for index in range(args.repeat):
                        text, code = REPLIES[index % len(REPLIES)]
                        params = folder, server.get_port()
                        if plain:
                            result = await asyncio.to_thread(popen_sample, *params, command, args.hold)
                        else:
                            result = await ep.sample(*params, loop.USER, command, args.hold)
                        rows[(text, code)].append(result)
                        await asyncio.sleep(.25)
                    for (text, code), samples in rows.items():
                        ep.report(f"{label} length={len(command)} exit={code} stderr={text!r}", samples, text, code)
        if requests != [SHORT] * (args.repeat * 2) + [LONG] * (args.repeat * 2):
            raise RuntimeError("Missing request or unexpected command")
        print(f"PASS {len(requests)} checked SSH commands, including {len(LONG)}-character command")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=20)
    parser.add_argument("--hold", type=float, default=6)
    args = parser.parse_args()
    if not 4 <= args.repeat <= 120 or not 2 <= args.hold <= 30:
        parser.error("Use 4..120 repetitions and 2..30 seconds per hold")
    asyncio.run(main(args))
