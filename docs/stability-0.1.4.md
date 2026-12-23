# SSHNet Share 0.1.4 Stability Review

Date: 2026-12-21

This guide documents the third stability review of SSHNet Share `0.1.4` and explains how to reproduce the results.

Each profile can use either of two tunnel modes. Existing profiles default to standard mode. Use an isolated test build for this review. The regular executable shares its application identifier with older versions, so running it or the installer could interfere with a client already in use.

## Final Build Results

| Scenario | Observed Result |
| --- | --- |
| P2-1, rate-limited desktop app | Eight streams shared 32 KiB/s and transferred data concurrently for 120.35 seconds. Verified payload throughput was approximately 29.3 KiB/s. No streams dropped and no tunnels reconnected. |
| New connections on a slow link | While eight streams continued transferring data, two additional HTTP CONNECT handshakes each took about 13.14 seconds. Verifying a 1 KiB echo on each new connection took about 13.05 seconds more. |
| P2-2, Python unavailable for one attempt | With a 3-second retry interval, the original port returned a valid echo 8.71 seconds after fault injection. The profile remained on the resume list throughout. |
| Other startup errors | The tests injected exit code 137 both with and without output, as well as exit codes 1 and 3. Proxy echo recovered in 8.61 to 8.81 seconds in every case. All resume records survived. |
| Concurrency and data integrity | The app completed 321 transfers totaling 1,687 MiB in 86.5 seconds. Every SHA-256 digest matched. Neither the HTTP nor the SOCKS5 tunnel reconnected. |
| Stream capacity and proxy restart | With 64 streams active, additional connections timed out and were rejected. After closing all streams, the test reopened 64 and verified each echo. Restarting the local proxy required no tunnel reconnect. |
| HTTP 407, SOCKS5 rejection of unauthenticated access, and a 1.5-second delay | Each case started on the first SSH session. Bidirectional data checks passed after authentication. |
| Forced termination of the test app | The helper exited in approximately 0.06 seconds. The port could be rebound immediately, no SSH child processes remained, and the resume records survived. |
| Real OpenSSH | Running as an unprivileged user on WSL Ubuntu 22.04, the test completed two heartbeat challenges and transferred 576,048 bytes in each direction. It verified 49 `G` frames, 49 `W` frames, a response after FIN, EOF, and successful port rebinding. |
| Windows and WSL helpers | Both platforms passed 300 rapid resets and 6,000 resets with blocked output. Application data, stale replies, and incorrect replies could not renew the lease. With output blocked, the lease expired after about 60.03 seconds on Windows and 60.01 seconds on WSL. |
| Regression suite | 81 Rust tests passed. The SSH integration test, skipped by default, passed with both an explicit disconnect and packet loss. All 53 Playwright tests passed, as did strict Clippy checks. |

All times below start at fault injection. Network conditions, the configured retry interval, and the point in the heartbeat cycle when the fault occurs affect recovery time.

| Fault | Port Released | Client Detected Fault | Original Port Listening Again | Proxy Data Verified |
| --- | --- | --- | --- | --- |
| Bidirectional packet loss without EOF, 3-second retry interval | 59.90 s | No separate measurement | 62.78 s | All nine streams verified within 64.06 s |
| One-way packet loss, 10-second retry interval | 56.88 s | 56.88 s | 68.18 s | 68.21 s |
| Helper suspended for 100 seconds, 10-second retry interval | 100.39 s | 64.29 s | 106.06 s | 106.13 s |

## Reproduce The Two P2 Issues

Run PowerShell from the project root on Windows. Follow the [development setup guide](dev-start.md) to prepare Rust, Node.js, the Windows OpenSSH client, and Python 3.11 or later with `asyncssh`, `pywin32`, and `psutil`. If you started from a source ZIP, run `npm ci` and `npm run build` first.

```powershell
$env:CARGO_TARGET_DIR = Join-Path (Get-Location).Path 'src-tauri\target\local-audit'
$smoke = python.exe -I -B tests/run_ssh_app_smoke.py --build-only | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$smoke.exe -or !$smoke.identifier) { throw 'Smoke build failed' }
foreach ($case in 'starve','hiccup','latency','probe','soak','up','freeze','appkill') {
    python.exe -I -B tests/regression/verify_app.py $case --exe $smoke.exe --identifier $smoke.identifier
    if ($LASTEXITCODE -ne 0) { throw "Failed $case" }
}
foreach ($case in 'silent137','killed','killed1','other3') {
    python.exe -I -B tests/regression/verify_app.py hiccup --flavour $case --exe $smoke.exe --identifier $smoke.identifier
    if ($LASTEXITCODE -ne 0) { throw "Failed $case" }
}
```

The four standalone scripts are in [tests/regression](../tests/regression/README.md). The tests check actual data, processes, and resume records and return a nonzero exit code on failure. Each build uses a unique app identifier, a separate user directory, and temporary keys. Run cases that share an identifier sequentially. The rate limit applies only to the byte stream between test processes. The scripts suspend or forcibly terminate only processes they started.

## Code Changes And Acceptance Criteria

| Review Item | Implementation And Checks |
| --- | --- |
| P2-1, P3-8 | The [Rust client](../src-tauri/src/lease.rs) sends heartbeat replies first, followed by control frames. Each stream can have at most one pending request for shared credit. The [helper](../src-tauri/src/lease_helper.py) prioritizes challenges and serves active streams in round-robin order. Eight streams sharing 32 KiB/s must all transfer useful data concurrently for at least 120 seconds without reconnecting. A separate test opens two more CONNECT sessions under full load and checks each handshake and data transfer. |
| P2-2, P3-1 | The [startup logic](../src-tauri/src/tunnel.rs) distinguishes an initial manual start from a reconnect or a restored session. On the initial start, clear evidence that the helper is unavailable triggers an immediate message. During recovery, helper startup errors preserve the resume record and trigger retries with backoff. A shared 750 ms deadline for collecting the exit code and stderr prevents misclassification when a pipe closes first. |
| P3-2, P3-3 | The helper discards queued messages for reset streams and limits new streams when control frames accumulate. It explicitly accepts connections and checks the listening socket. Tests cover 6,000 resets with output blocked, continued data transfer after 300 rapid resets, and cleanup after a fatal listener error. |
| P3-4 | For 60 seconds after the first port conflict in auto-release mode, the [retry policy](../src-tauri/src/tunnel_reconnect.rs) retries that port at the configured interval. Network and helper errors do not restart this timer. Normal backoff then limits login attempts if the port stays busy. |
| P3-5 | [Credential handling](../src-tauri/src/tunnel_output.rs) prevents remote stderr from causing password deletion in auto-release mode. Standard mode requires all three conditions for deletion, namely exit code 255, no successful authentication, and clear evidence of a failed login. A manual stop, disabling reconnect, a confirmed authentication failure, or a failed host key check still stops recovery. |
| P3-6 | In auto-release mode, [proxy detection](../src-tauri/src/proxy.rs) probes only the configured loopback port. Standard mode can fall back to another detected local proxy. HTTP 407 and SOCKS5 rejection of the no-authentication method count as evidence of the protocol. The probe waits up to 3 seconds for a response and uses no proxy credentials. Clients must still authenticate. The test authenticates with mock credentials before comparing the echoed bytes. |
| P3-7 | Each profile supports 64 active streams and eight additional FIFO queue slots. Each queued connection can wait up to 500 ms. The helper closes additional connections when the queue is full or the wait expires. The client reserves four slots for tasks that are still closing. |
| P3-9 | A dedicated error message reports unexpected output from login scripts on stdout. Cargo, Tauri, npm, and the app information screen show the same version. The build produces a Windows x64 executable and an NSIS installer. |

### Protocol Changes

`G` is a connection-level acknowledgment with stream ID 0 and an empty payload. Each direction allows 16 data frames in flight, each up to 16 KiB. The receiver sends `G` immediately after reading a complete `D` frame, returning credit even if the stream has already reset. The per-stream `W` acknowledgment is sent only after the receiver writes the data to the destination TCP socket. This prevents a slow stream from exhausting the shared credit available to other streams. A sender must send `F` after all preceding data for that stream.

Only a valid reply to the outstanding challenge renews the lease. One-way connectivity, incorrect or stale replies, and ordinary application traffic cannot renew it. SSH must deliver bytes it has already accepted in order. Slow links can still introduce significant latency. If a blockage lasts longer than the lease, the helper releases the port as a precaution. A suspended helper cannot run its timer until execution resumes.

The client runs its own embedded helper on every connection. Connections from different versions maintain separate protocol state. No files need to be installed on the server. Always pair the client with its bundled helper.

## Additional Verification

Run the [desktop and Rust regression checks](auto-release.md) and the [supplementary checks for the four standalone scripts](../tests/regression/README.md). The standard and auto-release desktop tests can reuse the isolated build created above. Use a dedicated test machine for high-rate resets. The optional WSL command assumes that Ubuntu 22.04 is already running.

```powershell
python.exe -I -B tests/ssh_app_smoke.py --exe $smoke.exe --identifier $smoke.identifier
python.exe -I -B tests/ssh_auto_release.py --exe $smoke.exe --identifier $smoke.identifier
wsl.exe -d Ubuntu-22.04 --exec /usr/bin/python3 -I -B tests/ssh_real_sshd.py
```

The last command requires an unprivileged Ubuntu 22.04 account with `bubblewrap`, Python, and the OpenSSH client and server installed. It uses only loopback addresses, a temporary account mapping, temporary keys, and a single-session `sshd -i` inside separate process and network namespaces. It exercises the real OpenSSH client and server, dash, the embedded helper command, heartbeats, binary data in both directions, TCP half-close, and port rebinding. Python drives the client side of the protocol. The Windows desktop tests exercise the actual Rust scheduler and Windows OpenSSH against an AsyncSSH server.

## Scope And Limitations

These tests require no production accounts, personal keys, or public proxy services. The review did not cover installation, upgrades, an actual power failure, or prolonged system sleep. Credential protection tests exercised the classification and decision functions without writing to Windows Credential Manager. The review also excluded continuous multi-day runs and performance testing over the public internet. The regular application uses the user's SSH configuration. The test build ignores it. The measurements used a local unsigned review build.
