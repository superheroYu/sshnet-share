# SSHNet Share 0.1.6 Release Guide

Date: 2026-12-24

This guide covers the upgrade from `0.1.5`, the changed behavior, the known limits and the verification of version `0.1.6`. See the [changelog](../CHANGELOG.md) for the list of changes. The tunnel modes, the [flow control settings](stability-0.1.5.md#flow-control) and the [proxy checks](stability-0.1.5.md#proxy-safety) are the same as in `0.1.5`.

## Upgrade Notes For 0.1.5

- Installing ends all shares. Only profiles with **Auto reconnect** return by themselves. Plan the upgrade for a time when all shares may stop.
- Profiles, settings, saved passwords and restart records keep their format. No setting has to be changed.
- To upgrade from `0.1.4`, read the [upgrade notes for `0.1.4`](stability-0.1.5.md#upgrade-notes-for-014) first. All of them still apply.

### Rollback To 0.1.5

Choose **Quit** in the tray menu and install `0.1.5`. Both versions use the same files, so nothing has to be converted. For a rollback to `0.1.4`, follow the [steps in the previous guide](stability-0.1.5.md#rollback-to-014).

## SSH Config

The profile editor offers the hosts of `~/.ssh/config` and its included files.

- While the editor is open, the list follows the files within a few seconds. It is also read again when the window gets the focus and when you choose a host.
- Choosing a host fills in the values that the file has at that moment. If the file cannot be read, the app uses the values it read last and shows a notification.
- If the chosen host is no longer in the file, the profile stays unchanged and a notification says so.
- A saved profile never changes by itself. To take over a changed address, choose the host again and save the profile. A running tunnel keeps its connection until you stop and start it.

## Main Window

- The header counts the running, connecting, stopping and failed tunnels.
- Next to an open side panel, some buttons show only their icons. The table leaves out the mode and the last connection. Both are in the tooltip of the profile name.
- A selection over several columns of the log is copied as whole log lines. A selection inside one column is copied as it is.

## Known Limits

The [known limits of `0.1.5`](stability-0.1.5.md#known-limits) still apply. These points are new:

- If the drive of the user folder is offline, or if another program is just replacing the SSH config, the editor can show **No SSH config hosts** until the next read.
- After **Ctrl+A** in the main window, the columns of the log are still copied as separate lines.

## Verification

**Keep the installed application and active tunnels running.** The runner builds a separate application without a window, with its own identifier, temporary profiles and temporary keys. All connections use loopback addresses. See the [test guide](../tests/regression/README.md) for the prerequisites and single scenarios.

```powershell
$target = "review-" + [guid]::NewGuid().ToString("N")
python.exe -I -B tests/run_stability.py --target $target
if ($LASTEXITCODE -ne 0) { throw 'Inspect the failed cases and their logs' }
```

The [plan](../tests/regression/windows.txt) has 93 commands and takes about two hours.

## Release Results

The complete plan ran with `0.1.6-dev.1` on GitHub-hosted Windows runners. This version has the same application and test code. Only the version number and the documents differ. The cases were split between eight machines and ran one after another on each. All 93 commands passed at the first attempt.

| Check | Result |
| --- | --- |
| Rust and Clippy | 176 unit tests passed. One integration test is ignored there and passed separately with an explicit disconnect and with dropped packets. Clippy passed with warnings treated as errors. |
| Frontend and Playwright | The frontend build and all 122 tests passed. They cover the SSH config, the layout next to the side panel in both languages and the copied log text. |
| Recovery | In a two-way outage without EOF, the helper exited after 58.0 seconds, and the original port worked again after 63.0 seconds. |
| Bandwidth drops | All upload, download and two-way cases at 8 and 16 KiB/s and the Weak network cases at 4 KiB/s kept their original tunnels. |
| Throughput at 200 ms RTT | Next to five slow readers, High throughput reached 4.5 MiB/s for downloads and 4.7 MiB/s for uploads. Stability reached 1.1 MiB/s, also beside 16 stopped peers. |
| Replaced proxies | All eight proxy change cases passed in both tunnel modes. |
| Installer | An unsigned test package replaced an installed `0.1.5` and kept a saved profile. The app then ran for 60 seconds without a warning, an error or a crash, and could be uninstalled. |
| Resource use | At most 823 dynamic ports and 1,191 `TIME_WAIT` entries were in use. |

## Test Scope

The tunnel cases use the isolated smoke build, Windows OpenSSH and a local AsyncSSH server on loopback addresses. The interface was tested in Chromium with a simulated backend. The following points were not tested:

- The layout in the real application window, a Windows display scale other than 100% and a screen reader
- A rollback, and the restart after an update installer could not be started
- Reading, writing or deleting a real entry in Windows Credential Manager
- Tray notifications and the tray menu in the real desktop
- A real SSH server, WSL or a production network
- A real power loss, sleep, Windows shutdown, a VPN change or a run lasting several days
- OpenSSH versions other than the one installed on the test computers
