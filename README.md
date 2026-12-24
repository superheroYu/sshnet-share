<div align="center">

<img src="assets/logo.png" alt="SSHNet Share" width="120" height="120" />

# SSHNet Share

**A Windows desktop client that brings local proxy endpoints to remote SSH servers via managed reverse tunnels.**

[![License: PolyForm NC 1.0.0](https://img.shields.io/badge/license-PolyForm%20NC%201.0.0-blue.svg)](LICENSE)
[![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D6.svg?logo=windows&logoColor=white)](#platform-support)
[![Version: v0.1.6](https://img.shields.io/badge/version-v0.1.6-blue.svg)](docs/stability-0.1.6.md)

[![Tauri 2](https://img.shields.io/badge/Tauri-2-FFC131.svg?logo=tauri&logoColor=white)](https://tauri.app)
[![React 19](https://img.shields.io/badge/React-19-61DAFB.svg?logo=react&logoColor=white)](https://react.dev)
[![Rust 2021](https://img.shields.io/badge/Rust-2021-DEA584.svg?logo=rust&logoColor=white)](https://www.rust-lang.org)

**English** · [简体中文](README.zh-CN.md)

<sub><a href="https://github.com/superheroYu/sshnet-share/releases/latest"><b>Download published version</b></a> · <a href="#screenshots">Screenshots</a> · <a href="#features">Features</a> · <a href="#architecture-overview">Architecture</a> · <a href="#development">Development</a> · <a href="#documentation">Docs</a></sub>

</div>

---

SSHNet Share is a Windows desktop client that brings one or more local proxy endpoints to remote SSH server environments through managed reverse tunnels, so server-side shells, developer tools, and services can use selected local network egress paths without deploying proxy services on the server.

<table>
  <tr>
    <td width="170"><b>Source version</b></td>
    <td><code>v0.1.6</code> &mdash; Stable release · <a href="docs/stability-0.1.6.md">Release checks</a></td>
  </tr>
  <tr>
    <td><b>Repository</b></td>
    <td><a href="https://github.com/superheroYu/sshnet-share">github.com/superheroYu/sshnet-share</a></td>
  </tr>
  <tr>
    <td><b>License</b></td>
    <td>Source-available under <a href="LICENSE">PolyForm Noncommercial License 1.0.0</a>. Noncommercial use is allowed; commercial use requires separate authorization from superheroYu &mdash; <a href="https://github.com/superheroYu/sshnet-share/issues">open an issue</a> to discuss.</td>
  </tr>
</table>

## Highlights

- **Multi-profile reverse tunnels** &mdash; route different local proxies through one or many SSH servers in parallel.
- **Windows-native trust** &mdash; Windows OpenSSH, Credential Manager, and an app-owned `known_hosts` for host key handling.
- **Productized observability** &mdash; filterable logs, runtime status, notification history, and redacted diagnostic export.
- **Tray-first desktop UX** &mdash; light/dark themes, optional silent autostart, and signed Tauri updater wiring.

---

## Screenshots

### Profiles

![Profiles page showing multiple SSH reverse tunnel profiles](assets/screenshots/profiles.png)

### Runtime Views

| Active Connections | Logs |
|:---:|:---:|
| ![Active Connections page showing running tunnels](assets/screenshots/connections.png) | ![Logs page with filters and export controls](assets/screenshots/logs.png) |

## Platform Support

The SSHNet Share `v0.1.6` desktop client is **Windows-only**. The current packaging, updater workflow, credential storage, and OpenSSH behavior checks target Windows desktop environments.

## Tech Stack

| Layer | Components |
|:---|:---|
| **Desktop shell** | Tauri 2 &mdash; Rust backend with a WebView frontend |
| **Frontend** | React 19 · TypeScript · Vite · lucide-react |
| **Backend** | Rust 2021 · serde / serde_json · zeroize · windows-sys · zip |
| **Windows integration** | OpenSSH Client · Credential Manager · tray · autostart · notifications · file dialogs · single-instance · updater hooks |
| **Packaging** | Tauri NSIS installer · signed updater artifacts · GitHub Releases |
| **Verification** | Rust unit tests · Playwright E2E · TypeScript build · clippy |

## Architecture Overview

- **React UI** owns the desktop experience: profile management, active connections, logs, settings, notifications, diagnostics, and release-facing copy.
- **Rust backend** owns privileged and system-facing work: profile validation and storage, credential references, OpenSSH argument construction, host key trust, tunnel lifecycle, process cleanup, logging, diagnostics, and updater checks.
- **Profiles** each own one local proxy endpoint and one remote loopback port. Running multiple profiles provides multi-port and multi-proxy routing across different local proxies, remote ports, or SSH servers.
- **Tunnels** run as managed Windows OpenSSH processes with an app-owned `known_hosts`. Standard uses `ssh.exe -N -T -R`. Auto-release runs a temporary Python helper over `ssh.exe -T` and carries TCP traffic and heartbeats over the session's standard streams.
- **IPC** flows through Tauri commands and events. Status changes and log entries are pushed to the UI so long-running tunnels can be monitored without shell access.
- **User data** stays local by default. Profiles, logs, known hosts, startup preferences, and diagnostic ZIPs are stored under the app data / log directories; diagnostics are exported manually and redacted before sharing.

## Architecture Diagrams

### High-level component map

```mermaid
flowchart LR
  classDef user fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#78350f
  classDef ui fill:#dbeafe,stroke:#2563eb,stroke-width:2px,color:#1e3a8a
  classDef backend fill:#fed7aa,stroke:#ea580c,stroke-width:2px,color:#7c2d12
  classDef storage fill:#f3f4f6,stroke:#6b7280,stroke-width:1px,color:#374151
  classDef tunnel fill:#ede9fe,stroke:#7c3aed,stroke-width:2px,color:#4c1d95
  classDef remote fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d

  User(["User"]):::user

  subgraph LocalHost["Local Windows host"]
    UI["React UI"]:::ui
    Backend["Rust backend"]:::backend
    SSH["ssh.exe<br/>(Windows OpenSSH)"]:::tunnel
    LocalProxies(["Local proxy endpoints<br/>127.0.0.1:local_port"]):::tunnel
    Profiles[("Profiles JSON")]:::storage
    Secrets[("Credential Manager")]:::storage
    KnownHosts[("known_hosts")]:::storage
    LogFiles[("Log files")]:::storage
    Updater(["Tauri updater"]):::storage
  end

  subgraph RemoteHost["Remote SSH host"]
    Server["SSH server"]:::remote
    RemoteApps(["Remote shell / tools / services"]):::remote
  end

  User --> UI
  UI -->|"Tauri commands"| Backend
  Backend -->|"events / logs"| UI
  Backend --> Profiles
  Backend --> Secrets
  Backend --> KnownHosts
  Backend --> LogFiles
  Backend --> Updater
  Backend ==>|"spawn / monitor"| SSH
  SSH ==>|"SSH session"| Server
  RemoteApps -->|"127.0.0.1:remote_port"| Server
  Server -.->|"reverse channel"| SSH
  SSH -->|"127.0.0.1:local_port"| LocalProxies

  style LocalHost fill:#f8fafc,stroke:#94a3b8,stroke-dasharray:5 5,color:#475569
  style RemoteHost fill:#f8fafc,stroke:#94a3b8,stroke-dasharray:5 5,color:#475569
```

### Standard tunnel startup and runtime flow

```mermaid
sequenceDiagram
  autonumber
  participant UI as React UI
  participant Backend as Rust backend
  participant SSH as ssh.exe
  participant Server as SSH server
  participant Remote as Remote apps
  participant Proxy as Local proxy

  Note over UI,SSH: Startup
  UI->>Backend: Start tunnel for profile
  Backend->>Backend: Validate profile, paths, host key, ports
  Backend->>SSH: Spawn hidden ssh.exe with explicit argv
  SSH->>Server: Open SSH session and reverse forward
  Backend-->>UI: Push connecting / running status events

  Note over Remote,Proxy: Reverse traffic
  Remote->>Server: Connect to remote loopback port
  Server->>SSH: Forward traffic through SSH channel
  SSH->>Backend: Connect to the private loopback relay
  Backend->>Proxy: Check the listener and connect to the configured proxy

  Note over SSH,UI: Monitoring and lifecycle
  SSH-->>Backend: stdout, stderr, and exit status
  Backend-->>UI: Push logs, failures, reconnects, stopped status
```

## Features

**Tunnel management**
- Multi-profile, multi-port SSH reverse tunnel management.
- Separate profiles for different local proxies, remote ports, SSH users, or SSH servers.
- Server settings from `~/.ssh/config`. The host list follows changes to the file while the app runs.
- Auto reconnect with manual stop cancellation.
- Active Connections view with per-tunnel details.

**Authentication and host trust**
- Key, Windows OpenSSH `ssh-agent`, and password authentication.
- Optional SSH password storage in Windows Credential Manager.
- Host Key scan, trust, and replacement confirmation using an app-owned `known_hosts`.

**Observability**
- Productized Logs page with profile filter, level filter, date range, preview, redacted export, and log storage size.
- Lightweight runtime log dock on profile and connection pages.
- Notification center event history.
- Local diagnostic ZIP export for manual issue reports.

**Desktop experience**
- Light and dark themes with system color mode support.
- Optional start on boot, with a silent startup mode for tray-first workflows.

**Distribution**
- Windows NSIS installer and Tauri updater wiring.

## Choosing a tunnel mode

Select **Tunnel mode** in each profile's General tab. Save, then stop and restart that tunnel to apply a change. Profiles using different modes can run together.

| | Standard (default for new and existing profiles) | Auto-release |
|---|---|---|
| Server requirements | OpenSSH reverse forwarding | Noninteractive commands, a POSIX-compatible shell and `python3` version 3.8 or newer |
| Fixed listener | Server SSH process | Temporary helper running as the SSH user on `127.0.0.1` |
| Lost connection | Server detects the dead session | Helper exits about 60 seconds after the last valid heartbeat response or sooner on EOF |
| Local proxy | Only the configured proxy port and protocol | Only the configured proxy port and protocol |

Auto-release requires no root privileges, server configuration edits or persistent installation. It executes the bundled helper in memory. Use an account authorized to run it, with clean command stdout. Missing prerequisites produce an error. The app never falls back to Standard automatically. The helper handles up to 64 concurrent TCP streams per profile for HTTP or SOCKS5. The server-side proxy environment variables stay the same. Other local users on the server may have access to its loopback port.

The helper sends a fresh challenge roughly every ten seconds and accepts only its matching response. Expiry closes its own sockets. It cannot evict existing listeners, clean up older Standard tunnels or guarantee that the underlying SSH transport has exited. Enable **Auto reconnect** to restore the tunnel after an interruption. Applications using it must retry interrupted requests. See the [mixed-mode proxy tests](docs/ssh-loopback.md#auto-release-and-standard-proxy-traffic).

Confirm the server operator allows proxy sharing through remote commands. The helper opens an ordinary user socket outside OpenSSH's native `AllowTcpForwarding` mechanism. Its `python3 -c` command and Base64 script may appear in process listings or audit logs. Up to 64 extra connections can wait for roughly 500 ms, or up to 2 seconds while earlier streams are closing. The helper closes connections beyond that limit. Proxy credentials remain the responsibility of the application using the proxy. UDP is unsupported.

In Advanced settings, choose a **Flow control** mode for each Auto-release tunnel. **Stability** caps each direction at 256 KiB and is the default for both new and upgraded profiles. **Weak network** limits the queue to 128 KiB. **High throughput** allows 1 MiB for stable, high-latency links. A sudden slowdown can delay a heartbeat behind data already inside SSH. For example, draining 1 MiB at 8 KiB/s takes 128 seconds, longer than the 60-second lease. Use Stability or Weak network on variable connections. The limits apply to unacknowledged data frames, excluding socket and application buffers.

Both modes use the selected endpoint. HTTP CONNECT must pass a bidirectional loopback challenge. A temporary 502, 503 or challenge timeout blocks sharing. With auto reconnect enabled the app keeps the recovery record and tries again. If the message says that the proxy did not reach the local check address, add a direct rule for `127.0.0.1` in the proxy software. If a trusted proxy requires authentication or blocks loopback, you can explicitly allow unverified HTTP for that profile and target. This can expose an unrelated local web service to other users on the server. Verify the service independently before granting the exception.

On Windows, new connections check the proxy listener's process ID and creation time. A replacement listener must pass a fresh check, even when an exception was granted to the original one. If the replacement fails verification, automatic recovery for that exception is disabled until you verify the service and start the tunnel manually. **Start all** in the tray does not count as that confirmation. Standard mode uses a private loopback relay for these checks. A standalone SSH command bypasses the app's relay. The app cannot detect a service changing behavior on the same listening socket. Edits apply on the next tunnel start. Stop a running tunnel to revoke an active share immediately. See the [listener checks](docs/stability-0.1.5.md#proxy-safety).

## Recovering the original port after a network outage or reboot

If Windows loses power or connectivity, the server may keep the previous SSH session and its remote listener alive. Other listeners or server forwarding restrictions can also cause `remote port forwarding failed`.

Enable **Auto reconnect** for the profile and use a key, a reachable SSH agent, or a previously saved password. Start the desired tunnels once in this version. Also enable **Launch at startup** to resume them after Windows sign-in. At each launch, SSHNet Share restores eligible tunnels that were running or retrying. Profile IDs in `resume.json` are paired with target digests in `resume-targets.json`. Legacy IDs bind to the saved targets on first launch, so verify the profiles before upgrading. Stopping, cancelling, deleting, disabling auto reconnect, or changing the connection target clears the corresponding entry.

If the original connection survives a brief outage it remains in use. A disconnect, an unavailable network or local proxy, or a failed bind on the requested remote port triggers retries. The first three retries use the configured interval. The delay then doubles up to 60 seconds, keeping longer configured intervals unchanged. With default settings the delays are 10, 10, 10, 20, 40 and 60 seconds, then once per minute until success or cancellation.

**Waiting for port** means the remote listener could not be established. The client waits for confirmation of the requested port before reporting success. Cancel a connection, authentication or retry from its profile row without blocking other profiles. The pre-authentication idle limit is 180 seconds. Once OpenSSH reports dispatching the helper, the helper has 30 seconds to start by default. In Advanced settings you can set this to 5–180 seconds. Three consecutive failures trigger a warning in the notification center. Authentication failures, host key verification failures and explicit forwarding prohibitions stop retries. The client never kills remote processes or switches remote ports automatically. The [local integration test](docs/ssh-loopback.md) reproduces port conflicts, a disconnect and an unresponsive server.

Windows OpenSSH may report `ssh: connect to host … port 22: Unknown error` when the network is unavailable. The client treats this as a connection failure. When restoring a previous tunnel it also retries unclassified SSH exits. The [desktop smoke test](docs/ssh-loopback.md#verify-the-apps-automatic-scheduler-and-restart) exercises the app's scheduler and startup recovery.

Auto-release uses the configured retry interval for busy ports during the first 60 seconds after a conflict. A helper startup failure during recovery retains the restart record and retries with backoff. An unavailable helper on a first manual start produces a diagnostic instead. Auto-release keeps saved passwords even when a remote command reports permission errors. Clear a changed password manually before entering a new one.

**Optional server-side cleanup for Standard mode**

Client-side `ServerAliveInterval` helps Windows detect a lost connection. To let an OpenSSH server clean up unresponsive clients, an administrator can add the following block at the end of `/etc/ssh/sshd_config`. Replace `sshnet_user` with the dedicated tunnel account. This applies to all SSH sessions for that account.

```sshconfig
Match User sshnet_user
    ClientAliveInterval 15
    ClientAliveCountMax 3
```

Keep an administrator session open, run `sudo sshd -t`, and verify the effective settings with `sudo sshd -T -C user=sshnet_user | grep '^clientalive'`. Once validated, reload the SSH service using the server's service manager and test a new connection. [OpenSSH estimates about 45 seconds](https://man.openbsd.org/sshd_config#ClientAliveCountMax) to disconnect an unresponsive client with these settings. Timing can vary.

Reloading leaves existing sessions untouched. If the error persists, check the listener on Linux with `sudo ss -ltnp 'sport = :27890'`, substituting the configured port. Verify session ownership and server forwarding policy before taking action. A port number alone cannot establish that a session is stale.

## Installation

Download the [stable Windows installer](https://github.com/superheroYu/sshnet-share/releases/latest) from GitHub Releases. This source tree builds `0.1.6`. Before replacing `0.1.5`, read the [upgrade notes](docs/stability-0.1.6.md#upgrade-notes-for-015). For `0.1.4`, start with the [earlier notes](docs/stability-0.1.5.md#upgrade-notes-for-014). The stable updater continues to follow the latest published release. See the [versioning and release guide](docs/release.md#versioning).

> [!WARNING]
> Early builds are not Windows code-signed. Windows may show **Unknown Publisher** or **SmartScreen** prompts. Only install builds downloaded from the project release page or another maintainer-confirmed channel.

Automatic update support is wired through Tauri updater and checks:

```text
https://github.com/superheroYu/sshnet-share/releases/latest/download/latest.json
```

## Feedback And Diagnostics

> [!NOTE]
> SSHNet Share does not automatically upload telemetry, analytics, crash reports, logs, or diagnostic data.

When reporting an issue, use the Help panel to export a diagnostic ZIP. The ZIP is saved locally under the app log directory and must be submitted manually by the user. It contains environment metadata, profile summaries, log storage information, and privacy-safe diagnostic logs. It does **not** include real host names, user names, profile names, private key paths, passwords, tokens, or raw log message bodies.

Report bugs and feedback at <https://github.com/superheroYu/sshnet-share/issues>.

> [!IMPORTANT]
> Do not paste private keys, passwords, raw diagnostic bundles, or unredacted host / user information into public issues.

## Development

**Prerequisites**

- Node.js and npm
- Rust stable MSVC toolchain
- Microsoft C++ Build Tools
- Microsoft Edge WebView2 Runtime
- Windows OpenSSH Client

**Install dependencies and run the desktop app**

```powershell
npm install
npm run tauri dev
```

**Run verification**

```powershell
npm run build
npm run test:e2e
& $env:USERPROFILE\.cargo\bin\cargo.exe test --locked
& $env:USERPROFILE\.cargo\bin\cargo.exe clippy --all-targets --locked -- -D warnings
git diff --check
```

**Build a Windows package locally**

See [`docs/package-build.md`](docs/package-build.md) for the two supported build modes: release-like updater artifacts with a signing key, or an install-only local smoke build with updater artifacts disabled by a temporary config override.

## Documentation

| Document | Purpose |
|:---|:---|
| [`README.zh-CN.md`](README.zh-CN.md) | Simplified Chinese README |
| [`LICENSE`](LICENSE) | PolyForm Noncommercial License 1.0.0 and required notices |
| [`CHANGELOG.md`](CHANGELOG.md) | Release history |
| [`SECURITY.md`](SECURITY.md) | Vulnerability reporting and diagnostic privacy policy |
| [`docs/file-navigation.md`](docs/file-navigation.md) | Where to start for each feature area |
| [`docs/release.md`](docs/release.md) | Release and updater checklist |
| [`docs/dev-start.md`](docs/dev-start.md) | Run the app from source without installing |
| [`docs/package-build.md`](docs/package-build.md) | Local Windows installer build tutorial |
| [`docs/smoke-test.md`](docs/smoke-test.md) | Finite pre-release smoke test |
| [`docs/ssh-loopback.md`](docs/ssh-loopback.md) | Local SSH recovery and desktop integration tests |
| [`docs/auto-release.md`](docs/auto-release.md) | Auto-release and proxy traffic verification |
| [`docs/stability-0.1.4.md`](docs/stability-0.1.4.md) | Version 0.1.4 stability review |
| [`docs/stability-0.1.5.md`](docs/stability-0.1.5.md) | Version 0.1.5 upgrade notes, flow control, proxy safety, known limits and verification |
| [`docs/stability-0.1.6.md`](docs/stability-0.1.6.md) | Version 0.1.6 upgrade notes, SSH config, known limits and verification |

---

<div align="center">
<sub>Source-available under <a href="LICENSE">PolyForm Noncommercial License 1.0.0</a></sub>
</div>
