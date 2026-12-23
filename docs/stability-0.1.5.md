# SSHNet Share 0.1.5 Release Guide

Date: 2026-12-23

This guide covers the upgrade from `0.1.4`, the new settings, the known limits and the verification of version `0.1.5`. See the [changelog](../CHANGELOG.md) for the list of changes. Standard remains the default tunnel mode.

## Upgrade Notes For 0.1.4

Plan the upgrade for a time when all shares may stop.

1. **The configured proxy is the only one used.** In Standard mode, `0.1.4` could switch to another local proxy or protocol that it had detected. This version stays blocked if the saved port or protocol is wrong. Run **Auto-detect proxy** in the profile editor and save the result first.
2. **An HTTP proxy must reach the app on `127.0.0.1`.** Version `0.1.4` tested a public address. The new check sends `CONNECT` to a temporary listener of the app. Add a direct rule for `127.0.0.1` in the proxy software if it routes loopback addresses elsewhere. The unverified HTTP exception is a last resort for a trusted port.
3. **Flow control starts with Stability.** Existing Auto-release profiles use 256 KiB per direction. Choose High throughput only for stable, high-latency links.
4. **Restart records gain a target digest.** On first launch the app binds each saved ID to the current target. Confirm the targets before upgrading.
5. **Saved passwords keep working for an unchanged server.** After a change of the host, port or user, enter the password again. If you changed one of them in `0.1.4` and have not connected since, choose **Clear saved password** for that profile before the upgrade. The old password does not name its port, so the app cannot tell that it belongs to another one.
6. **An HTTP proxy that requires a sign-in is blocked by default.** In Auto-release mode, version `0.1.4` accepted its answer `407`. The app cannot verify such a proxy. Permit the unverified HTTP exception for the profile only if you trust the port.
7. **The Auto-release helper has 30 seconds to start.** Version `0.1.4` waited up to 180 seconds without output. For a server with a slow sign-in script, raise **Helper startup timeout** in the profile.

### Rollback To 0.1.4

1. Before the upgrade, choose **Quit** in the tray menu and copy `%APPDATA%\com.sshnet.share`. Closing the window only hides the app. The copy does not include passwords from Windows Credential Manager.
2. Before you go back, choose **Clear saved password** in this version for every profile whose host, port or user you have changed since the upgrade. Version `0.1.4` finds a password by its profile only and would send the new one to the old server. Then choose **Quit** in the tray menu.
3. Move the current `%APPDATA%\com.sshnet.share` elsewhere and put the copy in its place. Do not merge the two folders. Delete `resume.json` from the restored folder before you start `0.1.4`. Otherwise `0.1.4` shares every tunnel in that file with the old settings, even one that you have stopped since. Start the tunnels that you need manually.
4. Version `0.1.4` ignores the newer profile fields and removes them the next time it writes `profiles.json`. A successful connection is enough for that. After another upgrade those profiles use the default flow control, startup timeout and proxy permission.
5. Version `0.1.4` rejects a private key path that contains a space and then cannot save any profile. Move the key to a path without spaces first.
6. Version `0.1.4` does not compare the server of a saved password. Clear the password there before you edit the host, port or user.
7. Version `0.1.4` leaves `resume-targets.json` unchanged. After another upgrade, check which tunnels were restored and start the others manually.

## Flow Control

Flow control is a setting of each Auto-release profile. A change takes effect at the next start of the tunnel.

| Setting | Payload In Flight Per Direction | Approximate Ceiling At 200 ms RTT | Use |
| --- | --- | --- | --- |
| Stability | 256 KiB | 1.25 MiB/s | Default for new and upgraded profiles |
| Weak network | 128 KiB | 0.625 MiB/s | Links with frequent sudden drops in bandwidth |
| High throughput | 1 MiB | 5 MiB/s | Stable links with high latency |

- Only the reply to a heartbeat renews the 60-second lease. Data that is already in flight must drain first. At 8 KiB/s, a full 1 MiB takes 128 seconds, so High throughput can lose the tunnel after a sudden drop to such a rate.
- A stalled write gets up to five minutes. If 32 or more writes are stalled at the same time, the limit falls to 45 seconds without progress. Idle connections have no such limit.
- With High throughput, seven or more receivers that stop reading can use the whole shared allowance. Use Stability if many receivers can stall.

## Proxy Safety

The app uses only the configured port and protocol. An HTTP proxy must pass a check through a temporary listener of the app. A SOCKS5 proxy is checked for its protocol negotiation only.

On Windows, each new connection verifies the process behind the proxy port. A replacement must pass a fresh check. If it fails, automatic recovery of an approved exception ends until you start the tunnel manually.

Permit the unverified HTTP exception only for a trusted service that cannot pass the normal check.

- Check the service before a manual start and after restarting Windows or the app. The app remembers the approved process only while it runs.
- Start the proxy before the tunnel. If the proxy is offline at a manual start, a later retry may accept the first service on that port.
- The app cannot detect a service that changes its behavior without replacing its listener.

## Known Limits

**Recovery**

- If `profiles.json` or `resume.json` cannot be read while the app launches, automatic restore is skipped for that launch and logged. The records stay on disk. Start the tunnels manually.
- If the app ends before a stop could be written, the next launch can share again. An event names this case. Installing an update skips the last attempt to write it. The same applies to a rejected replacement proxy, which only the runtime log names.
- If a saved change needs an old restart record of `0.1.4` to be removed and `profiles.json` then cannot be written, that tunnel has no restart record until it connects again. The same applies to the other records of `0.1.4` if `profiles.json` could not be read at launch and at the first start. Start these tunnels manually after a restart.
- While other programs use the whole processor of the Windows computer, downloads through Auto-release can fall to about 0.1 MiB/s. They recover when processor time is available again.
- After a replaced proxy was verified, a tunnel that is still reconnecting has no restart record until it connects or schedules its next retry. If the app exits in that period, start the tunnel manually.
- Automatic restore skips a saved profile that is not valid, without a message. Starting it manually shows the error.
- The app does not restart itself after a crash. Its SSH processes end with it.

**Starting and passwords**

- If the saved profiles cannot be read, a manual start uses the settings shown in the window. **Start all** and automatic reconnect do not start anything then.
- **Start all** can skip a profile whose stop was still running at the click. The notification then counts fewer started tunnels, and the runtime log names the profile.
- Selecting several profiles in the main window and choosing **Start** still counts as a manual start for each one. Check the local proxies first if one may have been replaced.
- In Standard mode, a server that offers only public key login makes the app delete the saved password, because the message is the same as after a wrong password. Enter it again once password login is back.
- A restart after a failed update installer ends tunnels without automatic reconnect. An app that was started silently at sign-in then shows only its tray icon.

**Paths, commands and logs**

- The copied SSH command is a reference. It contains placeholders and must be completed before use.
- Enter a private key path without quotation marks. A quoted path can be saved, but `ssh.exe` receives the quotes and may not find the key.
- A private key path cannot contain `%`. An application data path containing text such as `${NAME}` cannot be passed to OpenSSH.
- OpenSSH for Windows 8.1 does not expand `%` in the `known_hosts` option. With a `%` in that path, the connection is refused and no host key is trusted by mistake.
- Read an exported log before you share it. Values of deleted or changed profiles and user names shorter than three characters are not masked. The diagnostic ZIP leaves out all message texts.

## Verification

**Keep the installed application and active tunnels running.** The runner builds a separate application without a window, with its own identifier, temporary profiles and temporary keys. All connections use loopback addresses.

- Set up the [Windows development environment](dev-start.md) and the Windows OpenSSH Client.
- Use Python 3.11 or later with `asyncssh`, `psutil` and `pywin32`. Git for Windows is needed for the shell parsing test.
- Run `npm ci` and `npx playwright install chromium` once.

```powershell
$target = "review-" + [guid]::NewGuid().ToString("N")
python.exe -I -B tests/run_stability.py --target $target
if ($LASTEXITCODE -ne 0) { throw 'Inspect the failed cases and their logs' }
```

The [plan](../tests/regression/windows.txt) has 93 commands and takes about two hours. They run one after another. The runner stops its own test if existing tunnels change or resources run low. See the [test guide](../tests/regression/README.md) for single scenarios.

## Release Results

The complete plan ran with the source of this version on GitHub-hosted Windows runners. The cases were split between eight machines and ran one after another on each. 92 of the 93 commands passed at the first attempt.

| Check | Result |
| --- | --- |
| Rust and Clippy | 175 unit tests passed. One integration test is ignored there and passed separately with an explicit disconnect and with dropped packets. Clippy passed with warnings treated as errors. |
| Frontend and Playwright | The frontend build and all 95 tests passed. |
| Recovery | After an SSH loss with a locked `profiles.json` and then a locked `known_hosts`, the app reconnected by itself after each release and recovered again after a restart. In a two-way outage without EOF, the helper exited after 57.9 seconds, and the original port worked again after 62.9 seconds. |
| Bandwidth drops | All upload, download and two-way cases at 4, 8 and 16 KiB/s kept their original tunnels. |
| Throughput at 200 ms RTT | High throughput reached 4.5 MiB/s for downloads and uploads. Stability reached 1.17 MiB/s, also beside 16 stopped receivers. |
| Replaced proxies | All eight proxy change cases passed in both tunnel modes. |
| Resource use | At most 1,615 dynamic ports and 1,582 `TIME_WAIT` entries were in use, both in `app-soak`. |

`prevoke` failed once and passed when repeated. After a proxy is rejected, the app removes the profile from `resume.json` first and from `resume-targets.json` right after it. The test read the second file between the two writes. A profile that is missing from `resume.json` is not restored, and the test confirmed this after a restart of the app. The test now waits for both files within the same limit of 12 seconds. After this change all eight cases of the script passed again, and the revocation test passed 26 of 26 times.

The release candidates were also tested on a workstation. Some throughput cases failed there while other programs used most of the processor. The same cases passed when they were repeated on the idle computer or on the hosted runners.

## Test Scope

All application cases use the isolated smoke build, Windows OpenSSH and a local AsyncSSH server on loopback addresses. The following points were not tested:

- Running the production EXE, and installing, upgrading, rolling back or uninstalling it
- The restart after an update installer could not be started
- Reading, writing or deleting a real entry in Windows Credential Manager
- Tray notifications and the tray menu in the real desktop, including **Start all** together with a stop or deletion in the main window
- A real SSH server, WSL or a production network
- An `ssh.exe` process that Windows cannot end
- A real power loss, sleep, Windows shutdown, a VPN change or a run lasting several days
- OpenSSH versions other than the one installed on the test computer
