# SSHNet Share Loopback Test Guide

Date: 2026-12-23

These scripts test the Auto-release helper, both tunnel modes and automatic recovery on one Windows computer. They use an isolated build of the app, Windows OpenSSH, an AsyncSSH server, and temporary keys, profiles and proxies on `127.0.0.1`. The proxies answer test requests only and never connect to the requested host. Any failed check returns a nonzero exit code.

## Prerequisites

- Follow the [loopback setup guide](../../docs/ssh-loopback.md). Use Python 3.11 or later with `asyncssh`, `psutil` and `pywin32`.
- Run the commands from the repository root as an ordinary user, one at a time.
- Do not pass the installed application to a script. Build a new isolated copy after a change to the Rust code or the Python helper.
- Do not run high-rate connection tests on a computer with active tunnels. WSL commands can start the services of the distribution. Use a separate test environment for both.

## Complete Plan

```powershell
python.exe -I -B tests/run_stability.py --list
$target = "review-" + [guid]::NewGuid().ToString("N")
python.exe -I -B tests/run_stability.py --target $target
```

| Option | Use |
| --- | --- |
| `--only NAME ...` | Run the named cases in the order of the [plan](windows.txt). Include `smoke` after a change to the source or the tests. |
| `--from-case NAME` | Continue at this case with the same build. |
| `$env:CARGO_BUILD_JOBS` | Lower the build load. The runner uses four jobs at most. |

The runner records the running SSHNet Share process and its SSH connections before the first case. It stops if one of them changes, or if 2,950 dynamic ports, 4,500 `TIME_WAIT` entries or less than 650 MiB of free memory are reached. Each case runs in its own Windows job and writes its own log. `runs.jsonl` holds the exit code, the time, the resource use and the SHA-256 values of the inputs, the log and the isolated executable. A failed check does not stop the other cases.

## Single Scenarios

Build the isolated copy once. The commands below use the variables from this block.

```powershell
$smoke = python.exe -I -B tests/run_ssh_app_smoke.py --build-only | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$smoke.exe -or !$smoke.identifier) { throw 'Smoke build failed' }
$fixture = @('--exe', $smoke.exe, '--identifier', $smoke.identifier)
python.exe -I -B tests/regression/verify_app.py probe @fixture
python.exe -I -B tests/regression/extra_app.py replace @fixture --delay 50
python.exe -I -B tests/regression/proxy_modes.py @fixture
python.exe -I -B tests/regression/flow_app.py park @fixture --flow stable --rtt 200 --kind both --streams 16
python.exe -I -B tests/regression/proxyx.py start @fixture --mode autoRelease --watch 30
```

The [plan](windows.txt) lists the parameters of every case. In all scripts `up` means from the app to the helper, which is a download through the proxy. `down` is the opposite direction.

| Script | Scenarios |
| --- | --- |
| `verify_helper.py`, `verify_shell.py`, `verify_exit.py` | The helper without the app: rapid resets, blocked output, slow streams, shell parsing and SSH exit codes. For Git Bash use `verify_shell.py --git-bash`. |
| `verify_app.py` | Proxy types, a missing Python after a disconnect, new connections on a slow link, mixed transfers, one-way loss, a frozen helper and a killed app. |
| `extra_app.py` | Throughput with added latency, replacement of 16 to 64 connections, full slots, silent servers, rejected logins and host keys, changed profiles during a retry, restart and an occupied port. |
| `extra_helper.py`, `exit_probe.py`, `exit_probe2.py` | Connection queue, invalid credits, heartbeat delay and exit behavior. |
| `network_app.py` | High latency, sudden drops in bandwidth, a silent outage, a slow server shell and blocked targets. |
| `proxy_modes.py` | Accepted and rejected proxies in both tunnel modes, with and without the HTTP exception. |
| `flow_app.py` | Flow control settings, slow and stopped readers, mass stalls, memory use, latency changes and restart. |
| `proxyx.py` | Replaced proxies while connected, idle, disconnected or during a check, edited profiles, and a locked restart record. |

`exit_probe.py --mode sshd` and `real_e2e.py` need WSL with Ubuntu 22.04, Bubblewrap and an OpenSSH server. They are not part of the plan.

## Acceptance Limits

| Area | Requirement |
| --- | --- |
| Bandwidth drop | The window is full at the moment of the drop. During at least 80 seconds of throttling every stream makes progress, heartbeats are answered and new requests succeed on the original tunnel. Afterwards each direction recovers at least half of its earlier rate. |
| Slow readers | A fast stream keeps at least half of its rate beside slow or stopped readers and recovers to 80% after they leave. |
| Lost connection | Without EOF the helper releases its port after about 60 seconds. The app restores the original port, and other tunnels keep transferring data. |
| Replaced proxy | No forwarded request reaches a replacement that fails the check, neither before nor after a restart of the app. |
| Data | Every transfer is verified byte for byte or by SHA-256, including responses after a half-close. |

Repeat a failed throughput case while the computer is idle before you treat it as a defect, and keep both logs. Lower fill thresholds such as `--min-peak` are for diagnosis only.
