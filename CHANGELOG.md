# Changelog

## 0.1.6 - 2026-12-24

Installing ends all shares. Read the [upgrade notes](docs/stability-0.1.6.md#upgrade-notes-for-015) before you replace `0.1.5`. Changes since `0.1.5`:

- Followed changes to `~/.ssh/config` and its included files while the profile editor is open. Choosing a host now fills in the values the file has at that moment, or the last ones read if the file cannot be read. Saved profiles are not changed.
- Refreshed the look of the main window and raised the contrast of secondary text. The header now counts tunnels by state.
- Kept the start and stop buttons, the search box and the log controls visible next to an open side panel, down to the smallest window size. When space is short, buttons show only their icons, and the table leaves out the mode and the last connection. Both stay in the tooltip of the profile name.
- Copied a selection over several log columns as whole log lines, and put IPv6 hosts in brackets before a port.

See the [release guide](docs/stability-0.1.6.md) for the known limits and the verification.

## 0.1.5 - 2026-12-23

Read the [upgrade notes](docs/stability-0.1.5.md#upgrade-notes-for-014) before you replace `0.1.4`. Changes since `0.1.4`:

- Upgraded Tauri from 2.11.2 to 2.13.1. The earlier version can corrupt memory when several threads use the application handle.
- Used only the configured proxy, and checked that an HTTP proxy reaches the app on `127.0.0.1`. New connections verify the Windows process behind the proxy port, and a replacement must pass a fresh check.
- Added per-profile flow control to Auto-release for unstable, ordinary and high-latency links, with progress timeouts for stalled streams and a configurable helper startup timeout.
- Bound saved SSH passwords to their user, host and port, and restart records to their targets.
- Made stopping durable, and kept automatic recovery alive while the saved profiles, `known_hosts` or a saved password cannot be read for a while.
- Protected `profiles.json` from being replaced after a failed read, and fixed lost or outdated edits in the profile editor.
- Supported Windows paths with spaces for `known_hosts` and private keys.
- Made **Start all** in the tray skip tunnels that were stopped, deleted or changed after the click.

See the [release guide](docs/stability-0.1.5.md) for the known limits and the verification.

## 0.1.4 - 2026-12-22

- Added per-profile auto-release tunnels alongside the default OpenSSH reverse forwarding mode. A user-level Python helper releases its own loopback listener when heartbeat replies stop.
- Prioritized heartbeat frames and limited outstanding data across each connection. Slow streams have separate write credits. The helper handles connection resets and briefly queues bursts at the 64-stream limit.
- Restored eligible tunnels on app startup. Temporary helper errors during recovery retain the restart record. A bounded wait reconciles SSH exit status with stderr, and remote command errors no longer erase saved passwords.
- Recognized HTTP and SOCKS5 authentication challenges during startup. Added specific diagnostics for proxy timeouts, shell output and helper launch errors.
- Added repeatable desktop, proxy, slow-link and real OpenSSH loopback tests. See the [review guide](docs/stability-0.1.4.md).

## 0.1.3 - 2026-07-16

- Added drag-and-drop reordering and move buttons for saved profiles.

## 0.1.2 - 2026-06-20

- Added a floating status overlay: a frameless, always-on-top translucent window that shows each connection's live status, ports, and uptime. Toggle it from the title bar button, the Settings page, or the tray menu.

## 0.1.1 - 2026-05-20

- Fixed the system tray right-click menu so it follows the selected interface language.

## 0.1.0 - 2026-05-19

- First public Windows test release candidate for SSHNet Share.
- Added multi-profile SSH reverse tunnel management with key, OpenSSH ssh-agent, and password authentication.
- Added app-managed `known_hosts` scan/trust/replace flow, auto reconnect, tray actions, logs, notification history, diagnostic ZIP export, NSIS packaging, and Tauri updater wiring.
- Hardened SSH argument handling to reject option-like host/user/key path values and avoid `user@host` argv ambiguity.
- Added source-available noncommercial licensing under PolyForm Noncommercial 1.0.0.

