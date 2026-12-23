"""Build a disposable copy of the desktop app and exercise its actual scheduler."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "src-tauri"
TARGET = Path(os.environ.get("CARGO_TARGET_DIR", APP / "target")).resolve()


def build_copy(folder, identifier):
    # Use the normal crate, commands, setup and tray. Only the test copy has
    # its own app ID, no webviews, a separate binary name and isolated ssh flags.
    for name in ("src", "capabilities", "icons"):
        shutil.copytree(APP / name, folder / name)
    for name in ("Cargo.toml", "Cargo.lock", "build.rs"):
        shutil.copyfile(APP / name, folder / name)
    with (folder / "Cargo.toml").open("a", encoding="utf-8") as manifest:
        manifest.write('\n[[bin]]\nname = "sshnet-loopback-smoke"\npath = "src/main.rs"\n')

    config = json.loads((APP / "tauri.conf.json").read_bytes())
    config["identifier"] = identifier
    config["app"]["windows"] = []
    config["build"]["frontendDist"] = []
    (folder / "tauri.conf.json").write_text(json.dumps(config), encoding="utf-8")
    source = folder / "src" / "ssh_auth.rs"
    rust = source.read_text(encoding="utf-8")
    anchor = "    args\n}"
    if rust.count(anchor) != 1:
        raise RuntimeError("Cannot isolate the SSH command for this build")
    # Keep the complete argument string visible for the fixture's identity check
    # even in optimized builds, which can inline short string literals in code.
    flags = ("-F NUL -o IdentityAgent=none -o IdentitiesOnly=yes "
             "-o GlobalKnownHostsFile=none -o ForwardAgent=no")
    isolated = (f'    let isolation = std::hint::black_box("{flags}");\n'
                '    args.splice(0..0, isolation.split_ascii_whitespace().map(str::to_owned));\n'
                + anchor)
    source.write_text(rust.replace(anchor, isolated), encoding="utf-8")
    subprocess.run(
        ["cargo", "build", "--locked", "--release", "--features", "tauri/custom-protocol",
         "--target-dir", str(TARGET), "--bin", "sshnet-loopback-smoke"],
        cwd=folder, check=True,
    )
    return TARGET / "release" / "sshnet-loopback-smoke.exe"


if __name__ == "__main__":
    if sys.platform != "win32":
        sys.exit("This test requires Windows and its OpenSSH client.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--auto-release", action="store_true", help="Test automatic port release with proxy traffic")
    parser.add_argument("--build-only", action="store_true",
                        help="Keep an isolated executable and identifier for the regression scenarios")
    args = parser.parse_args()
    script = "ssh_auto_release.py" if args.auto_release else "ssh_app_smoke.py"
    identifier = "com.sshnet.loopback." + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="sshnet_build_") as temp:
        exe = build_copy(Path(temp), identifier)
        if args.build_only:
            # Give each suite a distinct exe and Windows single-instance ID.
            destination = TARGET / "review" / identifier
            destination.mkdir(parents=True, exist_ok=False)
            copy = shutil.copyfile(exe, destination / exe.name)
            print(json.dumps({"exe": str(copy), "identifier": identifier}), flush=True)
            sys.exit(0)
        print(f"Testing {exe} with identifier {identifier}", flush=True)
        subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "tests" / script),
             "--exe", str(exe), "--identifier", identifier],
            check=True,
        )
