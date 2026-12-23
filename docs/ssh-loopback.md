# SSHNet Share Loopback Test Guide

Date: 2026-12-22

This guide explains how to test tunnel recovery on Windows using the Rust client, Windows `ssh.exe`, and an AsyncSSH server on `127.0.0.1`. The tests require no remote account, external proxy, or network configuration changes.

## Prerequisites

- Set up the [Windows development environment](dev-start.md).
- Install `asyncssh`, `pywin32`, and `psutil` in a Python 3.11 or later interpreter. The fixture was tested with AsyncSSH 2.21.1.
- Run the PowerShell commands from the repository root.

## Standard Tunnel Recovery

Run both modes to test an explicit disconnect and an unresponsive SSH server.

```powershell
python.exe -I -B tests/ssh_loopback.py
python.exe -I -B tests/ssh_loopback.py --blackhole
```

The script asks Cargo to build the library test executable and runs only the ignored test `app::tests::loopback_retry_cycle`. To reuse a build, append `--exe` followed by the path to that executable. Allow about a minute for the second mode after compilation. This test drives attempts at a fixed three-second interval. Its recovery times apply only to this fixture. The desktop scheduler is tested separately below.

### What To Verify

The same randomly allocated port should appear in each `[loopback]` line. Both commands should exit with code zero.

1. `busy` indicates an exclusive Windows listener blocked the first bind. The fixture releases it.
2. `listening` confirms the retry bound that same port.
3. After one second, `disconnect` closes the SSH connection. In the second mode, `blackhole` leaves TCP open and discards SSH packets until the client's keepalives time out.
4. `busy` appears again because the fixture kept the old listener alive. It releases the socket after this failed bind.
5. A final `listening` confirms recovery on the original port.

The fixture creates temporary keys and `known_hosts` in a restricted directory and cleans up its child processes. It checks SSH forwarding acknowledgements and real socket conflicts. It transfers no proxy traffic and does not measure how quickly a production SSH server will reclaim a session after a Windows power loss.

## Verify The App's Automatic Scheduler And Restart

Run the desktop smoke test separately to exercise the actual Tauri startup, SSH monitor, retry scheduler and saved recovery state.

```powershell
python.exe -I -B tests/run_ssh_app_smoke.py
```

The command builds a dedicated release executable with a fresh app identifier, no WebViews and SSH options that isolate it from personal configuration, keys and the authentication agent. The test briefly runs a tray app in a temporary Windows user profile whose path contains spaces, so the real `ssh.exe` must accept such paths for the private key and `known_hosts`. Its configuration, keys and logs are removed on exit. The mock proxy performs the real bidirectional HTTP CONNECT challenge against the verified test process. The [proxy verification tests](../tests/regression/proxy_modes.py) separately exercise both permission settings.

Expect four bind failures and retry delays of about 3, 3, 3 and 6 seconds. Once connected, the test locks `profiles.json` for 12 seconds and closes the SSH session. The app must keep retrying without starting `ssh.exe` until the lock is released. The test then interrupts the next handshake. After the app recovers, the test repeats the lock and the disconnect with `known_hosts`. The fixture then forcibly stops its own process tree and restarts the app with the same saved files. The first handshake after restart also fails. A final `restart confirmed` line and exit code zero mean the app reconnected on the original port and recorded a new connection time without user input.

The Rust unit test `windows_connect_errors_are_retryable_before_authentication` covers the Windows OpenSSH message `ssh: connect to host 192.0.2.1 port 22: Unknown error`. The desktop test uses an unsupported handshake to exercise the fallback for an unclassified SSH exit. Neither test disables the computer's network.

## Auto-Release And Standard Proxy Traffic

Run the three-profile test and the standalone helper checks from the repository root. The first command builds a new isolated copy of the Tauri executable. Run the desktop test commands one at a time because they reuse the same test binary path.

```powershell
python.exe -I -B tests/run_ssh_app_smoke.py --auto-release
python.exe -I -B tests/ssh_lease_helper.py --timeout
```

The desktop test sends traffic through two auto-release tunnels (HTTP CONNECT and SOCKS5) and one Standard HTTP tunnel. It verifies concurrent binary transfers, responses after TCP half-close, an occupied port, abrupt disconnects, a real 60-second lease expiry without EOF, unaffected streams, restart and retry after a failed handshake. The server checks the exact expected SSH command, then runs the same helper bytes locally in an isolated Python process. No arbitrary shell commands are run. See the [auto-release verification guide](auto-release.md).

The standalone test uses only Python's standard library and runs on Windows or Linux. It also verifies the 64-stream limit, flow control, bad frames, and expiry with a blocked output pipe. It takes slightly more than one minute with `--timeout`.

## Earlier Listener Ownership Experiment

```powershell
python.exe -I -B tests/ssh_lease_demo.py
```

This early prototype runs two local SSH clients signed in as the same test user. A mock server handles a fixed command and binds an exclusive loopback socket. A live client answers a fresh challenge on its session channel. The test stops renewing the first lease while leaving the SSH transport open. After 1.5 seconds the handler releases its own socket. The second client can bind the port, and the first client cannot evict it. An unrelated listener also remains untouched.

This historical experiment checks listener ownership and expiry only. The mixed-mode test above covers the actual transport. For the distinction between an SSH session and forwarded connections, see [RFC 4254, section 7.2](https://www.rfc-editor.org/rfc/rfc4254.html#section-7.2).

## Additional Verification

- For latency changes, bandwidth drops, blocked streams and proxy replacement, see the [`0.1.5` release guide](stability-0.1.5.md) and the [test guide](../tests/regression/README.md).
- For bandwidth, authentication, restart, overload, and OpenSSH checks, see the [0.1.4 stability review](stability-0.1.4.md).
- WSL commands can start the distribution's existing services. Run those checks only in an approved environment.

To build an isolated desktop executable for these checks, run the command below. It prints a JSON object containing the executable path and matching app identifier.

```powershell
python.exe -I -B tests/run_ssh_app_smoke.py --build-only
```
