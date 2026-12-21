# SSHNet Share Auto-Release Verification Guide

Date: 2026-12-21

This guide explains how to verify proxy traffic, port ownership, and recovery after a lost connection on a development machine. All test endpoints use the local loopback interface. The test proxies handle the HTTP CONNECT probe locally. The tests require no production server account, external proxy, administrator privileges, or changes to the SSH service configuration.

## Verification Results

See the [0.1.4 stability review](stability-0.1.4.md) for the current results. The table below preserves the earlier development baseline for comparison.

| Scenario | Earlier Development Results |
| --- | --- |
| Three profiles in mixed modes | All 9 concurrent connections passed byte-for-byte checks in each round. The rounds covered initial startup, recovery after a lost connection, and an application restart with one additional handshake failure. |
| Auto-release HTTP | The listener returned about 5 seconds after an explicit disconnect. When the test simulated a lost connection without EOF, the port became available for rebinding after about 60.05 seconds. The client restored the listener after about 65.61 seconds. |
| Other tunnels | Existing long-lived connections over auto-release SOCKS5 and standard HTTP continued to pass data checks throughout the failures. All 3 ports could be rebound after shutdown. |
| Standalone helper | With output blocked and stale replies replayed, the helper released the port after about 60.02 seconds on Windows with Python 3.13.9 and about 60.05 seconds as an unprivileged user on WSL Ubuntu 22.04 with Python 3.10.12. |
| Regression checks | All 71 regular Rust tests passed, along with 1 additional SSH test run separately for both failure scenarios. All 53 Playwright tests passed, and Clippy passed with warnings treated as errors. |

These timings are observations from the baseline run. The three-profile test used Windows OpenSSH, a local AsyncSSH test server, and the actual helper. The Linux test exercised the helper separately. Recovery times vary by network and server.

## Quick Verification

Run the following commands from the project root on Windows. Set up the [development environment](dev-start.md), Windows OpenSSH Client, and Python 3.11 or later. The test interpreter needs `asyncssh`, `pywin32`, and `psutil`. The remote helper itself uses only the Python 3.8 or later standard library.

```powershell
python.exe -I -B tests/run_ssh_app_smoke.py --auto-release
python.exe -I -B tests/ssh_lease_helper.py --timeout
```

Both commands should exit with code 0. The first builds the test application and runs a full 60-second connection loss test. The second also waits for the real lease to expire. Run desktop integration tests sequentially so concurrent builds cannot overwrite the same test executable. For a quick helper check, omit `--timeout` from the second command.

### Desktop Integration Test

[`run_ssh_app_smoke.py`](../tests/run_ssh_app_smoke.py) copies the current Rust and Python sources into a temporary directory, generates a unique application identifier, disables the WebView, and adds SSH options to isolate configuration, agent access, and identities. The test build uses the same startup recovery, scheduler, tunnel, heartbeat, and proxy transport code as the release build. A separate tray icon appears briefly. The test manages only the process tree it creates.

[`ssh_auto_release.py`](../tests/ssh_auto_release.py) allocates temporary ports and keys, then starts a local AsyncSSH server, HTTP CONNECT and SOCKS5 proxies, and an echo service. The desktop application uses the real Windows `ssh.exe`. The test server accepts only predefined standard forwarding requests and an exact match for the expected helper command. It verifies the embedded script byte for byte and runs the same helper code in an isolated Python process. It never passes the received command to a system shell.

| Check | Pass Criteria |
| --- | --- |
| Mixed modes | Standard HTTP, auto-release HTTP, and auto-release SOCKS5 profiles run concurrently. Only the standard profile requests native SSH port forwarding. |
| Port already in use | The test reserves the target port for auto-release HTTP before startup. The helper fails to start, and the existing listener remains operational. Once the test releases the port, the application retries the same port. |
| Binary integrity | Each profile opens three concurrent TCP connections. Each connection sends 1,048,613 random bytes and closes its write side. The response must contain an exact copy of the payload followed by the trailing data that the server generates only after receiving EOF. |
| Explicit disconnect | The test closes the SSH connection for auto-release HTTP. The helper exits, and the client recovers automatically and resumes transferring data. |
| Connection loss without EOF | The test drops SSH traffic while keeping the old helper's input pipe open. The helper must time out and exit on its own. The test then binds the original port exclusively. After the test releases its listener, the client must resume forwarding on that same port. |
| Failure isolation | Throughout the failure, the test sends random data over the other two long-lived connections, checks the responses, and confirms that neither tunnel restarted. |
| Application restart | The test forcibly stops its own process tree and preserves the application's recovery record. On restart, the application automatically restores all three tunnels. The test forces one reconnection handshake failure for auto-release HTTP, verifies that the recovery list remains intact, and repeats the transfer over all nine connections. |
| Final cleanup | The helpers exit, and all three fixed ports can be rebound. |

The test uses a 3-second retry interval. Total recovery time depends on where the failure falls in the heartbeat cycle, when the client detects the disconnect, and the retry interval. **The 60-second lease starts at the last valid heartbeat reply.** A real network outage can interrupt TCP requests in progress. Applications using the proxy should retry those requests.

### Standalone Helper And Linux Checks

[`ssh_lease_helper.py`](../tests/ssh_lease_helper.py) runs the bundled helper directly. It verifies exclusive port ownership, the 64-stream limit, slot reuse, isolation of blocked streams, TCP half-close in both directions, malformed frames, standard input closure, and port rebinding. With `--timeout`, the script blocks the helper's output pipe and repeatedly sends stale and incorrect replies to confirm that they cannot renew the lease.

Run the Linux check as an unprivileged user in an isolated test environment. The following example assumes that Ubuntu 22.04 is already running under WSL.

```powershell
wsl.exe -d Ubuntu-22.04 --exec /usr/bin/python3 -I -B tests/ssh_lease_helper.py --timeout
```

## Code Review Checklist

- [Profiles and processes](../src-tauri/src/app.rs) support two values for `tunnelMode`, `standard` and `autoRelease`. Older profiles without this field default to standard mode. Changing modes invalidates the previous recovery record. The backend reports the active mode separately in the runtime status.
- [SSH options](../src-tauri/src/ssh_auth.rs) disable connection sharing and SSH forwarding in auto-release mode. The noninteractive remote command embeds only the bundled script and the validated decimal port number. It never includes the profile name, login password, or local proxy address.
- The [Rust transport](../src-tauri/src/lease.rs) and [Python helper](../src-tauri/src/lease_helper.py) exchange binary frames over SSH standard input and output. Each frame contains a 1-byte type, a 4-byte identifier, a 4-byte payload length, and the payload. Integers use network byte order. Each data frame carries up to 16 KiB of proxy traffic. In 0.1.4 each direction allows up to 16 frames awaiting connection credit (`G`) across the SSH connection and up to 16 frames awaiting write credit (`W`) per TCP stream. Logs stay separate from the binary stream.
- The helper listens only on `127.0.0.1` and allows only one outstanding random heartbeat challenge at a time. In auto-release mode the client connects only to the configured local proxy port. Each helper tracks its own lease and terminates only its own process. A port conflict never triggers action against another process.
- [Recovery and retries](../src-tauri/src/tunnel_reconnect.rs) follow each profile's reconnect settings. Automatic recovery requires auto reconnect to be enabled and credentials suitable for unattended authentication. A listener left behind by a standard tunnel still belongs to its original SSH connection. Auto-release mode cannot take it over retroactively.

### Proxy Selection

The application sends `CONNECT example.com:443` to the local HTTP proxy. A real proxy may contact that destination. Auto-release accepts status 2xx or 407 as protocol evidence. A successful status alone cannot prove that the service forwards traffic. Standard mode can select a different local proxy if it cannot recognize the configured endpoint. Check the selected proxy before using the tunnel. Other users on the server may be able to access its loopback port.

## Additional Regression Checks

```powershell
cargo test --manifest-path src-tauri/Cargo.toml --locked
cargo clippy --manifest-path src-tauri/Cargo.toml --all-targets --locked -- -D warnings
npm run build
npm run test:e2e
python.exe -I -B tests/ssh_loopback.py
python.exe -I -B tests/ssh_loopback.py --blackhole
python.exe -I -B tests/run_ssh_app_smoke.py
```

The regular Rust suite skips one test that requires a temporary SSH server. Each `ssh_loopback.py` command runs that test. Playwright uses a mock backend. The final command exercises the actual scheduler in standard mode. These tests do not cover every server login script or permission policy, or a physical power loss on Windows.
